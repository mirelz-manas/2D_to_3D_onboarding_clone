"""Per-user daily limits on paid jobs (Meshy 2D -> 3D, try-on 2D -> 2D).

A slot is reserved before the paid call and given back if that call fails before anything is
charged. Days are UTC. Limits come from config: QUOTA_3D_PER_DAY and QUOTA_2D_PER_DAY.
Unset, empty or "unlimited" = no limit (the default); a number = that many per user per day;
0 blocks that kind of job entirely.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from fastapi import HTTPException

import config
from store import LimitReached, get_store

KINDS = {"3d": ("QUOTA_3D_PER_DAY", "3D generations"), "2d": ("QUOTA_2D_PER_DAY", "model placements")}
UNLIMITED = {"", "unlimited", "none", "off", "-1"}


def _day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _id(user: str, kind: str, day: str | None = None) -> str:
    return f"{user}|{day or _day()}|{kind}"


def limit(kind: str) -> int | None:
    """Jobs allowed per user per day, or None for no limit."""
    raw = config.get(KINDS[kind][0]).lower()
    if raw in UNLIMITED:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def reserve(user: str, kind: str) -> str | None:
    """Take one slot for today or raise 429. Returns the slot id for release(), or None
    when there is no limit (nothing is counted)."""
    n = limit(kind)
    if n is None:
        return None
    rid = _id(user, kind)
    try:
        if n == 0:
            raise LimitReached(rid)
        get_store().incr("quota", rid, 1, limit=n, ttl=3 * 86400)
    except LimitReached:
        label = KINDS[kind][1]
        reset = 86400 - (time.time() % 86400)
        raise HTTPException(429, f"Daily limit reached: {n} {label} per person per day. "
                                 f"It resets in {int(reset // 3600)} h {int(reset % 3600 // 60)} min (00:00 UTC).") from None
    return rid


def release(rid: str | None) -> None:
    if rid:
        get_store().incr("quota", rid, -1)


def usage(user: str) -> dict:
    st = get_store()
    out = {}
    for kind in KINDS:
        used = (st.get("quota", _id(user, kind)) or {}).get("n", 0)
        out[kind] = {"used": int(used), "limit": limit(kind)}
    return out
