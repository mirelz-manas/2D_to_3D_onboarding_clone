import { lazy, Suspense, useEffect, useState } from 'react'
import { BrowserRouter, Link, Route, Routes } from 'react-router-dom'
import { api, QUOTA_EVENT, SIGNED_OUT_EVENT, type Me } from './api'
import Catalogue from './pages/Catalogue'
import Login from './pages/Login'
import Studio from './pages/Studio'

// Dev-only fixture tool; the only screen that loads library GLBs directly.
const RenderTool = lazy(() => import('./pages/RenderTool'))

/** Which 2D->3D generator the backend is using; re-checked every 30 s so adding a key shows up. */
function useGenerator() {
  const [gen, setGen] = useState<{ g3: string; g2: string } | null>(null)
  useEffect(() => {
    let live = true
    const check = () =>
      api
        .health()
        .then((h) => live && setGen({ g3: h.generator_3d, g2: h.generator_2d ?? 'mock' }))
        .catch(() => live && setGen(null))
    check()
    const t = setInterval(check, 30_000)
    return () => {
      live = false
      clearInterval(t)
    }
  }, [])
  return gen
}

/** Who is signed in: undefined while checking, null when nobody is. */
function useSession() {
  const [user, setUser] = useState<string | null | undefined>(undefined)
  useEffect(() => {
    api
      .me()
      .then((m) => setUser(m.user))
      .catch(() => setUser(null))
    const out = () => setUser(null)
    window.addEventListener(SIGNED_OUT_EVENT, out)
    return () => window.removeEventListener(SIGNED_OUT_EVENT, out)
  }, [])
  return [user, setUser] as const
}

export default function App() {
  const [user, setUser] = useSession()
  if (user === undefined) return null
  if (user === null) return <Login onSignedIn={setUser} />
  return <Shell user={user} onSignOut={() => api.logout().finally(() => setUser(null))} />
}

/** Paid jobs left today; refreshed after each job starts. */
function useQuota() {
  const [q, setQ] = useState<Me['quota'] | null>(null)
  useEffect(() => {
    const load = () =>
      api
        .me()
        .then((m) => setQ(m.quota))
        .catch(() => {})
    load()
    window.addEventListener(QUOTA_EVENT, load)
    return () => window.removeEventListener(QUOTA_EVENT, load)
  }, [])
  return q
}

function Shell({ user, onSignOut }: { user: string; onSignOut: () => void }) {
  const gen = useGenerator()
  const quota = useQuota()
  // only kinds with a daily limit are shown; with none, the chip is hidden
  const limited = quota
    ? (['3d', '2d'] as const).flatMap((k) => {
        const { limit, used } = quota[k]
        return limit === null ? [] : [`${Math.max(0, limit - used)}/${limit} ${k.toUpperCase()}`]
      })
    : []
  return (
    <BrowserRouter>
      <header className="topbar">
        <Link to="/" className="brand">
          <span className="brand__mark" aria-hidden>
            <svg viewBox="0 0 32 32" width="22" height="22">
              <circle cx="16" cy="18" r="9" fill="none" stroke="currentColor" strokeWidth="2" />
              <path d="M11 7h10l-5 6z" fill="currentColor" />
            </svg>
          </span>
          <span className="brand__name">Atelier</span>
          <span className="brand__tag">Jewellery asset studio</span>
        </Link>
        <nav className="topbar__nav">
          {gen && (
            <span className="chip chip--outline" title="Which generators the backend is using">
              <i className="dot dot--live" /> 3D: {gen.g3 === 'meshy' ? 'Meshy live' : 'mock'} · 2D: {gen.g2 === 'tryon' ? 'try-on API live' : 'saved results'}
            </span>
          )}
          {limited.length > 0 && (
            <span className="chip chip--outline topbar__quota" title="Paid jobs you can still start today (resets 00:00 UTC)">
              Left today: {limited.join(' · ')}
            </span>
          )}
          <span className="topbar__user" title="Signed in">
            {user}
          </span>
          <button className="btn btn--sm btn--ghost topbar__signout" onClick={onSignOut}>
            Sign out
          </button>
        </nav>
      </header>
      <main>
        <Routes>
          <Route path="/" element={<Catalogue />} />
          <Route path="/c/:category" element={<Catalogue />} />
          <Route path="/asset/:assetId" element={<Studio />} />
          <Route path="/tools/renders" element={<Suspense fallback={null}><RenderTool /></Suspense>} />
        </Routes>
      </main>
    </BrowserRouter>
  )
}
