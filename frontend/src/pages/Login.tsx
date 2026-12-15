import { useState, type FormEvent } from 'react'
import { api } from '../api'

export default function Login({ onSignedIn }: { onSignedIn: (user: string) => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(false)
  const [show, setShow] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      const r = await api.login(username.trim(), password, remember)
      setPassword('')
      onSignedIn(r.user)
    } catch (err) {
      setError((err as Error).message)
      setBusy(false)
    }
  }

  return (
    <div className="login">
      <form className="login__card" onSubmit={submit} noValidate>
        <div className="login__brand">
          <span className="brand__mark" aria-hidden>
            <svg viewBox="0 0 32 32" width="22" height="22">
              <circle cx="16" cy="18" r="9" fill="none" stroke="currentColor" strokeWidth="2" />
              <path d="M11 7h10l-5 6z" fill="currentColor" />
            </svg>
          </span>
          <span className="brand__name">Atelier</span>
        </div>
        <h1 className="login__title">Sign in</h1>
        <p className="login__sub">Jewellery asset studio · internal preview</p>

        <div className="field">
          <label htmlFor="login-user">Username</label>
          <input
            id="login-user"
            className="input"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            autoFocus
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </div>

        <div className="field">
          <label htmlFor="login-pass">Password</label>
          <div className="login__pass">
            <input
              id="login-pass"
              className="input input--mono"
              type={show ? 'text' : 'password'}
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
            <button type="button" className="login__show" onClick={() => setShow((v) => !v)} aria-label={show ? 'Hide password' : 'Show password'}>
              {show ? 'Hide' : 'Show'}
            </button>
          </div>
        </div>

        <label className="login__remember">
          <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
          <span>
            Remember me <em>for 30 days on this device</em>
          </span>
        </label>

        {error && (
          <p className="login__error" role="alert">
            {error}
          </p>
        )}

        <button className="btn btn--primary btn--block" type="submit" disabled={busy || !username.trim() || !password}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
        <p className="login__foot">Access is by invitation. Ask the team for an account.</p>
      </form>
    </div>
  )
}
