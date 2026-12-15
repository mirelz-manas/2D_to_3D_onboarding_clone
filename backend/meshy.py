"""Meshy Multi-Image to 3D client (jobs.py moves jobs forward).

API reference: https://docs.meshy.ai/en/api/multi-image-to-3d
  POST {base}/multi-image-to-3d          -> {"result": "<task id>"}
  GET  {base}/multi-image-to-3d/{id}     -> task object (status, progress, model_urls, task_error, ...)

Meshy keeps API results for at most 3 days and its download URLs are signed and
expire, so a finished model is downloaded straight away into storage and served
from there. Only the standard library is used for HTTP.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "https://api.meshy.ai/openapi/v1"

# The request body we send, minus the images. Mirrors the payload agreed for this project;
# image_urls / texture_image_urls are filled in per job. Edit here to change generation options.
DEFAULT_OPTIONS: dict = {
    "ai_model": "meshy-7.1",
    "should_remesh": False,
    "save_pre_remeshed_model": False,
    "image_enhancement": True,
    "moderation": False,
    "enable_pbr": True,
    "should_texture": True,
    "pose_mode": "a-pose",
    "auto_size": True,
    "origin_at": "center",
    "target_formats": ["glb", "usdz"],
}

MAX_IMAGES = 4  # Meshy accepts 1-4 images; the first is treated as the front view.
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
GIVE_UP_AFTER_S = 60 * 60  # docs: wait at least 60 minutes from created_at before giving up


class MeshyError(Exception):
    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after

    @property
    def transient(self) -> bool:
        return self.status in (0, 408, 429) or self.status >= 500


class MeshyClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL):
        if not api_key:
            raise ValueError("MESHY_API_KEY is empty")
        self._key = api_key
        self.base_url = base_url.rstrip("/")

    # ------------------------------------------------------------------ http
    def _request(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict | list:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "atelier-prototype/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                msg = json.loads(raw).get("message") or raw
            except Exception:
                msg = raw or e.reason
            ra = e.headers.get("Retry-After") if e.headers else None
            raise MeshyError(e.code, str(msg)[:500], float(ra) if ra and ra.replace(".", "", 1).isdigit() else None) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise MeshyError(0, f"Could not reach Meshy: {getattr(e, 'reason', e)}") from None

    # ------------------------------------------------------------------ api
    def create_multi_image_to_3d(self, image_data_uris: list[str], options: dict | None = None) -> str:
        body = {**DEFAULT_OPTIONS, **(options or {}), "image_urls": image_data_uris, "texture_image_urls": image_data_uris}
        out = self._request("POST", "/multi-image-to-3d", body, timeout=120)
        task_id = out.get("result") if isinstance(out, dict) else None
        if not task_id:
            raise MeshyError(502, f"Unexpected create response from Meshy: {str(out)[:200]}")
        return task_id

    def get_task(self, task_id: str) -> dict:
        out = self._request("GET", f"/multi-image-to-3d/{task_id}")
        if not isinstance(out, dict):
            raise MeshyError(502, "Unexpected task response from Meshy")
        return out

    @staticmethod
    def download(url: str, dest: Path, timeout: float = 120) -> int:
        """Download a signed asset URL (no auth header: the signature is the credential)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "atelier-prototype/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res, open(tmp, "wb") as fh:
                while chunk := res.read(1 << 16):
                    fh.write(chunk)
        except urllib.error.HTTPError as e:
            tmp.unlink(missing_ok=True)
            raise MeshyError(e.code, f"Download failed ({e.code}); the signed URL may have expired") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            tmp.unlink(missing_ok=True)
            raise MeshyError(0, f"Download failed: {getattr(e, 'reason', e)}") from None
        tmp.replace(dest)
        return dest.stat().st_size


def image_data_uri(path: Path) -> str:
    ext = path.suffix.lower()
    mime = IMAGE_TYPES.get(ext) or mimetypes.guess_type(path.name)[0]
    if ext not in IMAGE_TYPES:
        raise ValueError(f"{path.name}: Meshy accepts .jpg, .jpeg, .png or .webp images")
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError(f"{path.name} is {size / 1e6:.1f} MB; Meshy allows 20 MB per image")
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


# ---------------------------------------------------------------------- job runner

STAGES = ["Sending images to Meshy", "Queued at Meshy", "Generating geometry & textures", "Downloading model",
          "Adding try-on markers"]


def config_from_env(file_values: dict | None = None) -> tuple[str, str, float]:
    """(api key, base url, poll seconds). A non-empty value in the env file wins over the
    process environment, so a key pasted into the file works without a restart."""
    vals = file_values or {}

    def get(name: str, default: str = "") -> str:
        return ((vals.get(name) or "").strip() or os.environ.get(name, "").strip() or default)

    return (
        get("MESHY_API_KEY"),
        get("MESHY_BASE_URL", DEFAULT_BASE_URL),
        float(get("MESHY_POLL_SECONDS", "5")),
    )
