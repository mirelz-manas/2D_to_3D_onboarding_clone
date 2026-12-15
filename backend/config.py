"""Settings, from (first match wins):

1. the backend env file (local development; re-read on every call, so edits need no restart),
2. the process environment (how a deployment sets plain settings),
3. AWS Secrets Manager, when SECRET_ID names a JSON secret (how a deployment sets secrets:
   MESHY_API_KEY, TRYON_API_URL, ORIGIN_VERIFY_SECRET, WORKER_SECRET). Cached for 5 minutes.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from dotenv import dotenv_values

BACKEND_DIR = Path(__file__).resolve().parent
# ATELIER_ENV_FILE: tests point this at a file that does not exist, so they never see real keys.
ENV_FILE = Path(os.environ.get("ATELIER_ENV_FILE") or BACKEND_DIR / ".env")
ON_LAMBDA = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))

_secret_cache: tuple[float, dict] = (0.0, {})
_secret_lock = threading.Lock()


def _file_values() -> dict:
    return dotenv_values(ENV_FILE) if ENV_FILE.is_file() else {}


def _secret_values() -> dict:
    global _secret_cache
    secret_id = os.environ.get("SECRET_ID")
    if not secret_id:
        return {}
    with _secret_lock:
        fetched, values = _secret_cache
        if time.time() - fetched < 300:
            return values
        import boto3

        raw = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]
        values = {k: str(v) for k, v in json.loads(raw).items()}
        _secret_cache = (time.time(), values)
        return values


def get(key: str, default: str = "") -> str:
    for source in (_file_values, lambda: os.environ, _secret_values):
        v = (source().get(key) or "").strip()
        if v:
            return v
    return default


def flag(key: str, default: bool) -> bool:
    v = get(key).lower()
    return default if not v else v in ("1", "true", "yes", "on")


def integer(key: str, default: int) -> int:
    try:
        return int(get(key) or default)
    except ValueError:
        return default


def values(*keys: str) -> dict:
    return {k: get(k) for k in keys}
