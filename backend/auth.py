"""Login for the Atelier backend: users, sessions, and the guard on every /api route.

* Passwords are stored only as scrypt hashes (user records); manage them with manage_users.py.
* A login creates a random session token. The browser gets it in an HttpOnly cookie; the server
  keeps only its SHA-256, with an expiry, so leaked session records cannot be replayed.
* Records live in the store (store.py): local files, or DynamoDB when deployed.
* "Remember me" gives a persistent cookie valid for REMEMBER_DAYS; without it the cookie lasts
  until the browser closes, and the server forgets it after SESSION_HOURS either way.
* Repeated wrong passwords lock that username (from that IP) for LOCK_MINUTES.
* State-changing requests must carry the X-Requested-With header the app's own client sends;
  a form or script on another site cannot add it, which blocks cross-site request forgery.

Settings (config.py):
  COOKIE_SECURE=1        send the cookie only over HTTPS (set this in any deployment)
  ORIGIN_VERIFY_SECRET   when set, every request must carry X-Origin-Verify with this value (CloudFront
                         adds it), so the Lambda function URL cannot be used directly; the visitor's IP
                         is then read from CloudFront-Viewer-Address
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import config
from store import get_store

COOKIE = "atelier_session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "atelier"
SESSION_HOURS = 12
REMEMBER_DAYS = 30
MAX_FAILURES = 5  # per username from one IP
MAX_FAILURES_ANY_IP = 20  # per username from all IPs together (slows a distributed guess)
LOCK_MINUTES = 15
SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}

# Paths reachable without a session.
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/logout"}
WORKER_PATH = "/events"  # async worker invocations (see jobs.py); they carry their own signature


def cookie_secure() -> bool:
    return config.flag("COOKIE_SECURE", False)


# --------------------------------------------------------------------------- users


def hash_password(password: str, salt: bytes | None = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return {"algo": "scrypt", "salt": salt.hex(), "hash": h.hex(), **{k: SCRYPT[k] for k in ("n", "r", "p")}}


def _verify(password: str, rec: dict) -> bool:
    params = {**SCRYPT, **{k: rec[k] for k in ("n", "r", "p")}}
    h = hashlib.scrypt(password.encode(), salt=bytes.fromhex(rec["salt"]), **params)
    return hmac.compare_digest(h.hex(), rec["hash"])


# A fixed hash to check against when the username is unknown, so timing does not reveal it.
_DUMMY = hash_password("not-a-real-password", b"\0" * 16)


def _end_sessions_of(username: str) -> None:
    st = get_store()
    for key, s in st.scan("session").items():
        if s.get("user") == username:
            st.delete("session", key)


def set_user(username: str, password: str) -> None:
    """Create or replace a user's password; ends that user's existing sessions."""
    get_store().put("user", username, {**hash_password(password), "created_at": time.time()})
    _end_sessions_of(username)


def remove_user(username: str) -> bool:
    st = get_store()
    if st.get("user", username) is None:
        return False
    st.delete("user", username)
    _end_sessions_of(username)
    return True


def list_users() -> list[str]:
    return sorted(get_store().scan("user"))


# --------------------------------------------------------------------------- sessions


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_session(username: str, remember: bool) -> tuple[str, float]:
    token = secrets.token_urlsafe(32)
    ttl = REMEMBER_DAYS * 86400 if remember else SESSION_HOURS * 3600
    now = time.time()
    get_store().put("session", _token_key(token),
                    {"user": username, "expires": now + ttl, "remember": remember, "created_at": now}, ttl=ttl)
    return token, now + ttl


def session_user(request: Request) -> str | None:
    token = request.cookies.get(COOKIE)
    if not token or len(token) > 100:
        return None
    st = get_store()
    s = st.get("session", _token_key(token))
    if not s or s["expires"] <= time.time() or st.get("user", s["user"]) is None:
        return None
    return s["user"]


def _end_session(token: str | None) -> None:
    if token and len(token) <= 100:
        get_store().delete("session", _token_key(token))


# --------------------------------------------------------------------------- guard


def client_ip(request: Request) -> str:
    """The visitor's address. X-Forwarded-For is not trusted: a visitor can write its first entry.
    Behind CloudFront (origin header verified) the address comes from CloudFront-Viewer-Address."""
    if config.get("ORIGIN_VERIFY_SECRET"):
        viewer = request.headers.get("cloudfront-viewer-address", "")
        if viewer:
            return viewer.rsplit(":", 1)[0].strip("[]")
    return request.client.host if request.client else "?"


def origin_ok(request: Request) -> bool:
    expected = config.get("ORIGIN_VERIFY_SECRET")
    if not expected:
        return True
    return hmac.compare_digest(request.headers.get("x-origin-verify", "").encode(), expected.encode())


async def guard(request: Request, call_next):
    """Require a session for /api/*, and the CSRF header on anything that changes state."""
    path = request.url.path
    if path == WORKER_PATH:
        return await call_next(request)  # verified by its signature in jobs.py
    if not origin_ok(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    if not path.startswith("/api/") or request.method == "OPTIONS":
        return await call_next(request)
    if request.method not in ("GET", "HEAD") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        return JSONResponse({"detail": "Missing request header"}, status_code=403)
    if path not in PUBLIC_PATHS:
        user = session_user(request)
        if not user:
            return JSONResponse({"detail": "Not signed in"}, status_code=401)
        request.state.user = user
    return await call_next(request)


# --------------------------------------------------------------------------- routes

router = APIRouter(prefix="/api/auth")


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    remember: bool = False


def _fail_id(key: tuple[str, str]) -> str:
    return hashlib.sha256(f"{key[0]}|{key[1]}".encode()).hexdigest()[:32]


def _recent_failures(key: tuple[str, str]) -> list[float]:
    rec = get_store().get("fail", _fail_id(key)) or {}
    now = time.time()
    return [t for t in rec.get("times", []) if now - t < LOCK_MINUTES * 60]


def _record_failure(key: tuple[str, str]) -> None:
    now = time.time()
    get_store().update("fail", _fail_id(key), lambda r: {
        "times": [t for t in (r or {}).get("times", []) if now - t < LOCK_MINUTES * 60][-50:] + [now]},
        ttl=LOCK_MINUTES * 60)


def _locked(key: tuple[str, str], limit: int) -> float:
    """Seconds left on a lockout, else 0."""
    recent = _recent_failures(key)
    return LOCK_MINUTES * 60 - (time.time() - recent[-limit]) if len(recent) >= limit else 0


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    key, key_all = (client_ip(request), body.username.lower()), ("*", body.username.lower())
    wait = max(_locked(key, MAX_FAILURES), _locked(key_all, MAX_FAILURES_ANY_IP))
    if wait:
        raise HTTPException(429, f"Too many failed attempts. Try again in {int(wait // 60) + 1} min.")
    rec = get_store().get("user", body.username)
    ok = _verify(body.password, rec or _DUMMY) and rec is not None
    if not ok:
        for k in (key, key_all):
            _record_failure(k)
        raise HTTPException(401, "Wrong username or password")
    get_store().delete("fail", _fail_id(key))
    _end_session(request.cookies.get(COOKIE))
    token, expires = _new_session(body.username, body.remember)
    response.set_cookie(
        COOKIE, token, httponly=True, secure=cookie_secure(), samesite="lax", path="/",
        max_age=int(expires - time.time()) if body.remember else None,
    )
    return {"user": body.username, "remember": body.remember}


@router.post("/logout")
def logout(request: Request, response: Response):
    _end_session(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/", secure=cookie_secure(), httponly=True, samesite="lax")
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    import quota

    return {"user": request.state.user, "quota": quota.usage(request.state.user)}
