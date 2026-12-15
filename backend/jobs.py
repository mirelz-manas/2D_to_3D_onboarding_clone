"""Paid generation jobs (Meshy 2D -> 3D, try-on 2D -> 2D): how they move forward.

Lambda freezes a function as soon as it has answered, so nothing here relies on a thread
outliving a request:

* advance(job_id) checks the provider once (at most every POLL_SECONDS) and records the new
  state. The status endpoint calls it on every poll from the browser; when not on Lambda a
  ticker thread also calls it, so jobs finish with no page open.
* Long steps (sending photos to the try-on API, downloading results, adding try-on markers,
  aligning images) are tasks run by dispatch(): a thread locally, or on Lambda an asynchronous
  invocation of this same function, delivered by the Lambda Web Adapter as POST /events with an
  HMAC signature (WORKER_SECRET).
* Claims are atomic store updates, so two pollers or a retried worker never finish a job twice.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import config
import meshy
import quota
import tryon
from store import get_store

log = logging.getLogger("jobs")

BACKEND_DIR = config.BACKEND_DIR
DATA_ROOT = BACKEND_DIR.parent
RENDERS = BACKEND_DIR / "fixtures" / "renders"
MARKER_SCRIPT = BACKEND_DIR / "markers" / "add_markers.py"
MARKER_CATEGORIES = {"rings", "earrings"}

ACTIVE = ("queued", "running")
POLL_SECONDS = 4.0
TASK_STALE_S = 16 * 60  # a worker task not done by now is assumed lost (Lambda max is 15 min)
SUBMIT_GRACE_S = 5 * 60  # a try-on job with no remote id this long after creation has failed
SIGNATURE_MAX_AGE_S = 15 * 60


# --------------------------------------------------------------------------- records


def get(job_id: str) -> dict | None:
    return get_store().get("job", job_id)


def save(job: dict) -> None:
    get_store().put("job", job["id"], job)


def patch(job_id: str, **fields) -> dict | None:
    return get_store().update("job", job_id, lambda j: {**j, **fields, "updated_at": time.time()} if j else None)


def fail(job_id: str, message: str) -> None:
    """End a job with a readable error; give back its quota slot if nothing was charged."""
    job = patch(job_id, status="failed", stage="Failed", error=message, task=None)
    if job and job.get("quota_slot") and not job.get("charged"):
        quota.release(job["quota_slot"])
        patch(job_id, quota_slot=None)


def _claim(job_id: str, test, **fields) -> dict | None:
    """Apply `fields` only if test(job) holds; returns the job when this caller won the claim."""
    won = {}

    def fn(j):
        if not j or not test(j):
            return None
        won["job"] = {**j, **fields, "updated_at": time.time()}
        return won["job"]

    get_store().update("job", job_id, fn)
    return won.get("job")


# --------------------------------------------------------------------------- polling


def advance(job_id: str) -> dict | None:
    """One step for an active job; cheap to call often. Returns the current job."""
    job = get(job_id)
    if not job or job.get("status") not in ACTIVE or job.get("provider") not in ("meshy", "tryon"):
        return job
    now = time.time()
    task = job.get("task")
    if task:
        if now - job.get("task_started_at", now) > TASK_STALE_S:
            if job.get("task_attempts", 1) >= 2:
                fail(job_id, f"The {task.replace('_', ' ')} step did not finish. Run it again.")
            else:
                start_task(job_id, task, retry=True)
        return get(job_id)
    if not _claim(job_id, lambda j: j.get("status") in ACTIVE and not j.get("task")
                  and now - j.get("checked_at", 0) >= POLL_SECONDS, checked_at=now):
        return job  # checked very recently, or by another poller just now
    try:
        if job["provider"] == "meshy":
            _step_meshy(job)
        else:
            _step_tryon(job)
    except Exception as e:  # noqa: BLE001 - a broken step must not break the status endpoint
        log.exception("advancing %s failed", job_id)
        if not isinstance(e, (meshy.MeshyError, tryon.TryOnError)):
            fail(job_id, f"Unexpected error while checking the job: {e}")
    return get(job_id)


def _meshy_client() -> meshy.MeshyClient:
    key, base, _ = meshy.config_from_env(config.values("MESHY_API_KEY", "MESHY_BASE_URL", "MESHY_POLL_SECONDS"))
    if not key:
        raise meshy.MeshyError(0, "MESHY_API_KEY was removed before this job finished")
    return meshy.MeshyClient(key, base)


def _tryon_client() -> tryon.TryOnClient:
    url = config.get("TRYON_API_URL")
    if not url:
        raise tryon.TryOnError("TRYON_API_URL was removed before this job finished")
    return tryon.TryOnClient(url)


def _step_meshy(job: dict) -> None:
    jid = job["id"]
    if time.time() - job["created_at"] > meshy.GIVE_UP_AFTER_S:
        return fail(jid, "Meshy did not finish within 60 minutes")
    try:
        task = _meshy_client().get_task(job["meshy_task_id"])
    except meshy.MeshyError as e:
        if not e.transient:
            fail(jid, f"Meshy: {e.message} ({e.status})")
        return  # transient: the next poll asks again
    status = task.get("status")
    progress = float(task.get("progress") or 0) / 100
    if status == "PENDING":
        ahead = task.get("preceding_tasks")
        patch(jid, status="queued", stage=f"Queued at Meshy ({ahead} ahead)" if ahead else "Queued at Meshy",
              stage_index=1, progress=0.02, meshy_status=status)
    elif status == "IN_PROGRESS":
        patch(jid, status="running", stage=meshy.STAGES[2], stage_index=2, progress=round(0.05 + 0.85 * progress, 3),
              meshy_status=status, started_at=job.get("started_at") or time.time())
    elif status == "SUCCEEDED":
        start_task(jid, "finalize_meshy")
    elif status in ("FAILED", "CANCELED", "EXPIRED"):
        err = task.get("task_error") or {}
        msg = err.get("message") or f"Task {status.lower()}"
        code = err.get("code") or err.get("type")
        patch(jid, meshy_status=status)
        fail(jid, f"Meshy: {msg}" + (f" [{code}]" if code else ""))


def _step_tryon(job: dict) -> None:
    jid = job["id"]
    if not job.get("tryon_job_id"):
        if time.time() - job["created_at"] > SUBMIT_GRACE_S:
            fail(jid, "The job stopped before it was sent to the try-on service. Run it again.")
        return
    if time.time() - job["created_at"] > tryon.GIVE_UP_AFTER_S:
        return fail(jid, "The try-on service did not finish within 20 minutes.")
    try:
        record = _tryon_client().status(job["tryon_job_id"])
    except tryon.TryOnError:
        return  # already paid for and asking again is free: try on the next poll
    if record is None:
        return fail(jid, "The try-on service no longer knows this job.")
    st = str(record.get("status") or "")
    if st in ("CREATED", "QUEUED"):
        patch(jid, status="queued", stage=tryon.STAGES[2], stage_index=2, progress=0.15, remote_status=st)
    elif st == "COMPLETED":
        start_task(jid, "finalize_tryon")
    elif st == "FAILED":
        reason = str(record.get("error") or "")
        fail(jid, tryon.failure_message(reason) + (f" [{reason}]" if reason else ""))
    else:  # processing: the API gives no progress figure, so creep towards 90 %
        elapsed = time.time() - (job.get("started_at") or job["created_at"])
        patch(jid, status="running", stage=tryon.STAGES[3], stage_index=3, remote_status=st,
              progress=round(min(0.9, 0.2 + 0.7 * elapsed / 90), 3))


# --------------------------------------------------------------------------- tasks


def start_task(job_id: str, task: str, retry: bool = False) -> bool:
    """Claim the job for `task` and run it in the background. False if someone else has it."""
    now = time.time()

    def free(j):
        if j.get("status") not in ACTIVE:
            return False
        return retry or not j.get("task")

    job = get(job_id)
    attempts = (job or {}).get("task_attempts", 0) + 1 if retry else 1
    if not _claim(job_id, free, task=task, task_started_at=now, task_attempts=attempts):
        return False
    dispatch(task, job_id)
    return True


def dispatch(task: str, job_id: str) -> None:
    if config.ON_LAMBDA and not config.flag("WORKER_INLINE", False):
        import boto3

        ts = int(time.time())
        payload = {"task": task, "job_id": job_id, "ts": ts, "sig": sign(task, job_id, ts)}
        boto3.client("lambda").invoke(FunctionName=config.get("WORKER_FUNCTION") or __import__("os").environ["AWS_LAMBDA_FUNCTION_NAME"],
                                      InvocationType="Event", Payload=json.dumps(payload).encode())
    else:
        threading.Thread(target=run_task, args=(task, job_id), name=f"{task}-{job_id}", daemon=True).start()


def sign(task: str, job_id: str, ts: int) -> str:
    secret = config.get("WORKER_SECRET")
    if not secret:
        raise RuntimeError("WORKER_SECRET is not set")
    return hmac.new(secret.encode(), f"{task}|{job_id}|{ts}".encode(), hashlib.sha256).hexdigest()


def verify(payload: dict) -> bool:
    try:
        task, job_id, ts, sig = payload["task"], payload["job_id"], int(payload["ts"]), str(payload["sig"])
    except (KeyError, TypeError, ValueError):
        return False
    if abs(time.time() - ts) > SIGNATURE_MAX_AGE_S or task not in TASKS or not config.get("WORKER_SECRET"):
        return False
    return hmac.compare_digest(sign(task, job_id, ts), sig)


def run_task(task: str, job_id: str) -> None:
    job = get(job_id)
    if not job or job.get("task") != task or job.get("status") not in ACTIVE:
        return  # finished or reclaimed meanwhile
    try:
        TASKS[task](job)
    except (meshy.MeshyError, tryon.TryOnError) as e:
        fail(job_id, e.message)
    except Exception as e:  # noqa: BLE001 - a job must end in a readable state
        log.exception("task %s for %s failed", task, job_id)
        fail(job_id, f"{task.replace('_', ' ').capitalize()} failed: {e}")


# ---- try-on: send the photos ------------------------------------------------------


def resolve_ref(ref: dict) -> Path:
    """A photo reference stored on a job -> a local file."""
    if "store" in ref:
        p = get_store().fetch(ref["store"])
        if not p:
            raise tryon.TryOnError("A photo for this job is no longer stored.", 404)
        return p
    base, rel = (DATA_ROOT, ref["data"]) if "data" in ref else (RENDERS, ref["render"])
    p = (base / rel).resolve()
    if base.resolve() not in p.parents or not p.is_file():
        raise tryon.TryOnError("A photo for this job is missing.", 404)
    return p


def submit_tryon(job: dict) -> None:
    jid = job["id"]
    person = tryon.read_photo(resolve_ref(job["photos"]["person"]), "model")
    jewelry = tryon.read_photo(resolve_ref(job["photos"]["jewelry"]), "product")
    client = _tryon_client()
    patch(jid, status="running", stage=tryon.STAGES[1], stage_index=1, progress=0.05)
    tid, uploads = client.create(person[1], jewelry[1], job["input"]["jewelry_type"])
    patch(jid, tryon_job_id=tid)
    send = lambda: (client.upload(uploads["person"], person[0], person[1], "person"),  # noqa: E731
                    client.upload(uploads["jewelry"], jewelry[0], jewelry[1], "jewelry"))
    send()
    status = client.start(tid)
    if status == 409:  # a photo did not arrive; the forms live 15 min, so re-send once
        send()
        if client.start(tid) == 409:
            raise tryon.TryOnError("The try-on service did not receive both photos (409).", 409)
    # started: the image is now paid for, so its quota slot is not given back on failure
    patch(jid, status="queued", stage=tryon.STAGES[2], stage_index=2, progress=0.12, started_at=time.time(),
          charged=True, task=None)


# ---- try-on: fetch and align the result -----------------------------------------


def finalize_tryon(job: dict) -> None:
    jid = job["id"]
    record = _tryon_client().status(job["tryon_job_id"]) or {}
    image = (record.get("outputs") or {}).get("image") if isinstance(record.get("outputs"), dict) else None
    if not image:
        return fail(jid, "The try-on service finished without an image.")
    patch(jid, stage=tryon.STAGES[4], stage_index=4, progress=0.95)
    st = get_store()
    prefix = f"edits/{jid}"
    d = st.workdir(prefix)
    size = _tryon_client().download(image, d / "result_raw.png")  # the API's image, untouched
    person = None
    try:
        person = resolve_ref(job["photos"]["person"]) if job.get("photos") else Path(job.get("person_path") or "")
    except tryon.TryOnError:
        pass
    aligned = tryon.align_result(job, d, person)
    st.commit(prefix, ["result_raw.png", "result.png", "before.png"])
    out = {**job["output"], "file_size_bytes": size, **aligned}
    patch(jid, output=out, status="succeeded", stage="Complete", stage_index=len(tryon.STAGES), progress=1.0,
          finished_at=time.time(), task=None)


# ---- Meshy: fetch the model and add try-on markers ---------------------------------


def add_markers(job: dict, folder: Path) -> dict:
    """Add M__OcclusionMarker / M__AttachPlaneMarker to a downloaded Meshy GLB.

    Meshy's file is kept as model_raw.glb; model.glb becomes the marked copy. Runs the
    generator in a subprocess (numpy/scipy/trimesh, a few hundred MB for a few seconds)
    so a crash or hang can't take the backend down. Never raises: on failure model.glb
    is Meshy's file unchanged and the report says why.
    """
    category = job["input"].get("category")
    if category not in MARKER_CATEGORIES:
        return {"status": "skipped", "warnings": [f"no marker generator for {category}"]}
    raw, glb, part = folder / "model_raw.glb", folder / "model.glb", folder / "model.markers.part.glb"
    if not raw.exists():
        glb.replace(raw)
    started = time.time()
    try:
        proc = subprocess.run([sys.executable, str(MARKER_SCRIPT), category, str(raw), str(part)],
                              capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            raise RuntimeError(lines[-1] if lines else f"exit code {proc.returncode}")
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        part.replace(glb)
        report.update(status="added", category=category, seconds=round(time.time() - started, 1))
        return report
    except Exception as e:  # noqa: BLE001 - any failure falls back to the unmarked model
        part.unlink(missing_ok=True)
        shutil.copyfile(raw, glb)
        msg = "timed out" if isinstance(e, subprocess.TimeoutExpired) else str(e)
        return {"status": "failed", "category": category, "warnings": [f"marker generation failed: {msg}"]}


def finalize_meshy(job: dict) -> None:
    jid = job["id"]
    client = _meshy_client()
    task = client.get_task(job["meshy_task_id"])  # fresh signed download links
    patch(jid, status="running", stage=meshy.STAGES[3], stage_index=3, progress=0.92, meshy_status="SUCCEEDED",
          charged=True)
    urls = task.get("model_urls") or {}
    if not urls.get("glb"):
        return fail(jid, "Meshy finished without a GLB in model_urls")
    st = get_store()
    prefix = f"generations/{jid}"
    folder = st.workdir(prefix)
    files = {"glb": client.download(urls["glb"], folder / "model.glb")}
    if urls.get("usdz"):
        files["usdz"] = client.download(urls["usdz"], folder / "model.usdz")
    if task.get("thumbnail_url"):
        try:
            files["thumbnail"] = client.download(task["thumbnail_url"], folder / "thumbnail.png")
        except meshy.MeshyError:
            pass  # a missing preview is not worth failing the job for
    patch(jid, stage=meshy.STAGES[4], stage_index=4, progress=0.96)
    markers = add_markers(job, folder)
    st.commit(prefix, ["model.glb", "model_raw.glb", "model.usdz", "thumbnail.png"])
    out = {**job["output"], "markers": markers}
    out.update(
        glb_url=f"/api/v1/generations/{jid}/output.glb",
        usdz_url=f"/api/v1/generations/{jid}/output.usdz" if "usdz" in files else None,
        thumbnail_url=f"/api/v1/generations/{jid}/thumbnail.png" if "thumbnail" in files else None,
        file_size_bytes=(folder / "model.glb").stat().st_size,
        consumed_credits=task.get("consumed_credits"),
    )
    if out.get("thumbnail_url"):
        out["preview_images"] = [out["thumbnail_url"], *out.get("preview_images", [])]
    patch(jid, output=out, status="succeeded", stage="Complete", stage_index=len(meshy.STAGES), progress=1.0,
          finished_at=time.time(), task=None)


TASKS = {"submit_tryon": submit_tryon, "finalize_tryon": finalize_tryon, "finalize_meshy": finalize_meshy}


# --------------------------------------------------------------------------- local ticker


def start_ticker(interval: float = POLL_SECONDS) -> None:
    """Not on Lambda: keep active jobs moving with no page open, as the old runner threads did."""
    if config.ON_LAMBDA:
        return

    def loop():
        while True:
            try:
                for jid, job in get_store().scan("job").items():
                    if job.get("status") in ACTIVE and job.get("provider") in ("meshy", "tryon"):
                        advance(jid)
            except Exception:  # noqa: BLE001
                log.exception("job ticker")
            time.sleep(interval)

    threading.Thread(target=loop, name="job-ticker", daemon=True).start()
