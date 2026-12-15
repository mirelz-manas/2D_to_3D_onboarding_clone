"""
Jewellery try-on API client (2D -> 2D: a product photo placed onto a model photo).

Ported from andes-web-tools/apps/image-to-3d (services/http/AwsOnModelTryOnService.ts and
awsJobCalls.ts, ADR 0008). The API is an unauthenticated AWS service in front of OpenAI's
image edit model; every started job is a paid image.

    POST {api}/jobs                {type, inputs: {person: mime, jewelry: mime}, params}
                                    -> {jobId, uploads: {person: {url, fields}, jewelry: {...}}}
    POST upload form (multipart)    fields first, then `file`; 204 on success
    POST {api}/jobs/{id}/start      queues the paid generation; 409 = a photo is missing
    GET  {api}/jobs/{id}            {status: CREATED|QUEUED|...|COMPLETED|FAILED,
                                     outputs: {image}, error}; 404 = unknown job

The result link is signed for an hour and deleted after seven days, so it is downloaded
straight away. A job is never resubmitted automatically: retrying is the user's call.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger("tryon")

MAX_PHOTO_BYTES = 10 * 1000 * 1000      # the API's limit per photo
SIZE, QUALITY = "1024x1024", "high"     # as in the andes adapter: quality sets the price of every image
POLL_SECONDS = 5.0
GIVE_UP_AFTER_S = 20 * 60               # a job held by OpenAI's rate limit only fails after 15 min
RETRY_DELAYS = (0.5, 1.5, 4.0)
SERVER_ERRORS = {500, 502, 503, 504}
JEWELRY_TYPE = {"rings": "ring", "earrings": "earring", "bracelets": "bracelet", "necklaces": "necklace"}

STAGES = ["Preparing photos", "Uploading photos", "Queued at try-on service", "Generating image", "Saving result"]

# The API documents failure reasons as prefixes and may add new ones.
FAILURE_RULES = [
    ("person is not a PNG, JPEG or WebP image", "The model photo is not a PNG, JPEG or WebP image."),
    ("jewelry is not a PNG, JPEG or WebP image", "The product photo is not a PNG, JPEG or WebP image."),
    ("the images were rejected by OpenAI's content filter", "The photos were rejected by OpenAI's content filter."),
    ("OpenAI 400:", "OpenAI could not use these photos."),
    ("openai unavailable", "OpenAI is busy right now. Try again in a few minutes."),
    ("openai is not configured", "The try-on service has no OpenAI key configured (operator issue)."),
    ("openai account has no quota left", "The try-on service's OpenAI account has no quota left (operator issue)."),
]


class TryOnError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.message, self.status = message, status


def sniff_mime(data: bytes) -> str | None:
    """The API wants the real type, so read the signature rather than trust a file name."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_photo(path: Path, role: str) -> tuple[bytes, str]:
    data = path.read_bytes()
    mime = sniff_mime(data)
    if not mime:
        raise TryOnError(f"The {role} photo must be a JPEG, PNG or WebP image.", 422)
    if len(data) > MAX_PHOTO_BYTES:
        raise TryOnError(f"The {role} photo is {len(data) / 1e6:.1f} MB; the try-on API takes at most 10 MB.", 422)
    return data, mime


def failure_message(reason: str) -> str:
    for prefix, message in FAILURE_RULES:
        if reason.startswith(prefix):
            return message
    return "The try-on service could not make this image."


class TryOnClient:
    def __init__(self, api_url: str):
        self.api_url = api_url.rstrip("/")

    def _send(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None,
              retry_on: set = SERVER_ERRORS | {429}, timeout: float = 15.0) -> tuple[int, object]:
        """One call with retries and backoff. Returns (status, parsed JSON or None); 0 = network failure."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            req = urllib.request.Request(url, data=body, method=method, headers={"Accept": "application/json", **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    status, raw = r.status, r.read()
            except urllib.error.HTTPError as e:
                status, raw = e.code, e.read()
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                status, raw = 0, str(getattr(e, "reason", e)).encode()
            if (status in retry_on or status == 0) and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = None
            if status == 0:
                raise TryOnError(f"Could not reach the try-on service: {raw.decode(errors='replace')}", 0)
            return status, parsed
        raise AssertionError("unreachable")

    @staticmethod
    def _refused(call: str, status: int) -> TryOnError:
        if status == 403 and call != "upload":
            return TryOnError("The try-on service is rate limiting this address (403). Try again later.", 403)
        if call == "upload":
            return TryOnError(f"The try-on service refused a photo upload ({status}).", status)
        return TryOnError(f"The try-on service refused the {call} call ({status}).", status)

    def create(self, person_mime: str, jewelry_mime: str, jewelry_type: str) -> tuple[str, dict]:
        body = json.dumps({
            "type": "jewelry-tryon",
            "inputs": {"person": person_mime, "jewelry": jewelry_mime},
            "params": {"jewelry_type": jewelry_type, "size": SIZE, "quality": QUALITY},
        }).encode()
        status, data = self._send("POST", f"{self.api_url}/jobs", body, {"Content-Type": "application/json"})
        if not 200 <= status < 300:
            raise self._refused("create", status)
        uploads = (data or {}).get("uploads") if isinstance(data, dict) else None
        job_id = (data or {}).get("jobId") if isinstance(data, dict) else None
        if not job_id or not isinstance(uploads, dict) or not all(
            isinstance(uploads.get(s), dict) and "url" in uploads[s] for s in ("person", "jewelry")
        ):
            raise TryOnError("The try-on service answered without a job id or upload forms.", status)
        return job_id, uploads

    def upload(self, form: dict, data: bytes, mime: str, name: str) -> None:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (form.get("fields") or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        # storage ignores every field after `file`, so it goes last
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                     f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        status, _ = self._send("POST", form["url"], b"".join(parts),
                               {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                               retry_on=SERVER_ERRORS, timeout=60.0)
        if not 200 <= status < 300:
            raise self._refused("upload", status)

    def start(self, job_id: str) -> int:
        status, _ = self._send("POST", f"{self.api_url}/jobs/{job_id}/start", b"")
        if status != 409 and not 200 <= status < 300:
            raise self._refused("start", status)
        return status

    def status(self, job_id: str) -> dict | None:
        """The job's record, or None when the service does not know the id."""
        status, data = self._send("GET", f"{self.api_url}/jobs/{job_id}")
        if status == 404:
            return None
        if not 200 <= status < 300:
            raise self._refused("status", status)
        return data if isinstance(data, dict) else {}

    def probe(self) -> tuple[bool, str]:
        """Free reachability check: asking about a job id that cannot exist should answer 404."""
        try:
            status, _ = self._send("GET", f"{self.api_url}/jobs/healthcheck-{uuid.uuid4().hex[:8]}",
                                   retry_on=set(), timeout=10.0)
        except TryOnError as e:
            return False, e.message
        if status == 404:
            return True, "reachable"
        return False, f"unexpected answer {status} to a status check (expected 404 for an unknown job)"

    def download(self, url: str, dest: Path) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=120) as r, open(part, "wb") as fh:
                while chunk := r.read(1 << 16):
                    fh.write(chunk)
        except (urllib.error.URLError, OSError) as e:
            part.unlink(missing_ok=True)
            raise TryOnError(f"Could not download the try-on image: {getattr(e, 'reason', e)}")
        part.replace(dest)
        return dest.stat().st_size


def align_result(job: dict, d: Path, person: Path | None) -> dict:
    """Cut the result and the model photo to the frame they share, for a before/after slider.

    The API returns a square image that crops a portrait photo. Writes result.png (aligned crop
    of the result) and before.png (the model photo cut to match). If the photo is unknown or no
    trustworthy match is found, result.png is the raw image and there is no before.png.
    """
    import shutil

    import align

    raw, out, before = d / "result_raw.png", d / "result.png", d / "before.png"
    try:
        if person and person.is_file():
            info = align.align(person, raw, before, out)
            if info.get("aligned"):
                log.info("try-on %s aligned to model photo: %s", job["id"], info)
                # ?v=: an older, unaligned result.png may still sit in a browser cache
                return {"image_url": f"/api/v1/generations/{job['id']}/result.png?v=aligned",
                        "before_url": f"/api/v1/generations/{job['id']}/before.png?v=aligned", "alignment": info}
            log.warning("try-on %s: no reliable alignment (%s); showing raw result", job["id"], info)
    except Exception:  # alignment is cosmetic: never fail a paid job over it
        log.exception("try-on %s: alignment failed; showing raw result", job["id"])
    before.unlink(missing_ok=True)
    shutil.copyfile(raw, out)
    return {"image_url": f"/api/v1/generations/{job['id']}/result.png", "before_url": None}
