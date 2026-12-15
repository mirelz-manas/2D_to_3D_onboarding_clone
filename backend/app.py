"""Atelier, jewellery asset prototype backend (FastAPI).

  * discovers jewellery assets (.glb) from category folders in the data root,
  * serves the pre-saved model images and cached reference renders,
  * stores uploads and product briefs (store.py: local files, or S3 + DynamoDB when deployed),
  * runs generation jobs: 2D -> 3D with Meshy (meshy.py) when MESHY_API_KEY is set and 2D -> 2D
    with the try-on API (tryon.py) when TRYON_API_URL is set, otherwise mocks that return saved
    results. POST creates a job, GET polls it until `status == "succeeded"`; jobs.py moves paid jobs on.
  * requires a signed-in session on every /api route (auth.py) and limits paid jobs per user (quota.py).
"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from dotenv import dotenv_values
from pydantic import BaseModel, Field

import auth
import config
import jobs
import meshy
import quota
import tryon
from store import STORAGE, LocalStore, get_store

BACKEND_DIR = Path(__file__).resolve().parent
DATA_ROOT = BACKEND_DIR.parent
# Reference renders of each GLB: committed fixtures, produced once with the /tools/renders page.
RENDERS = BACKEND_DIR / "fixtures" / "renders"
# Jobs, briefs, uploads and results live in the store (store.py): storage/ locally, S3 + DynamoDB deployed.
ENV_FILE = BACKEND_DIR / ".env"

IGNORED_DIRS = {"backend", "frontend", "node_modules", ".claude", ".git"}
CATALOG_FILE = BACKEND_DIR / "catalog.json"
CATALOG: dict = {}
_catalog_mtime = 0.0


def _refresh_catalog() -> None:
    """Re-read catalog.json when it changes, so fixtures can be edited without a restart."""
    global _catalog_mtime
    mtime = CATALOG_FILE.stat().st_mtime
    if mtime != _catalog_mtime:
        CATALOG.clear()
        CATALOG.update(json.loads(CATALOG_FILE.read_text()))
        _catalog_mtime = mtime


_refresh_catalog()

app = FastAPI(title="Atelier mock generation API", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)


def env_value(key: str) -> str | None:
    """A setting (config.py: env file, process environment, then Secrets Manager)."""
    return config.get(key) or None


# Every /api route needs a signed-in session (see auth.py). The app is served from one origin, so
# cross-origin access is off unless ALLOWED_ORIGINS lists origins (comma-separated).
app.middleware("http")(auth.guard)
app.include_router(auth.router)


def require_dev_tools() -> None:
    """Developer-only routes (render fixtures, source GLBs). A deployment sets DEV_TOOLS=0."""
    if (env_value("DEV_TOOLS") or "1").lower() in ("0", "false", "no", "off"):
        raise HTTPException(404)


def _cors_origins() -> list[str]:
    return [o.strip() for o in (env_value("ALLOWED_ORIGINS") or "").split(",") if o.strip()]


@app.middleware("http")
async def catalog_reloader(request, call_next):
    _refresh_catalog()
    return await call_next(request)


# --------------------------------------------------------------------------- catalogue


def _prettify(stem: str, category: str) -> tuple[str, str | None]:
    """Turn a file stem into a display name and an optional SKU."""
    sku = None
    m = re.match(r"^([a-z]{2})_(\d{6,})_(.+)$", stem)
    if m:
        sku = f"{m.group(1).upper()}-{m.group(2)}"
        stem = m.group(3)
    words = stem.replace("-", " ").replace("_", " ").strip()
    singular = CATALOG["categories"].get(category, {}).get("singular", category.rstrip("s").title())
    name = words.title()
    if re.fullmatch(r"\d+ Markers", name):
        name = f"{singular} · {name}"
    elif singular.lower() not in name.lower():
        name = f"{name} {singular}"
    return name, sku


def discover_assets() -> dict[str, dict]:
    assets: dict[str, dict] = {}
    for folder in sorted(p for p in DATA_ROOT.iterdir() if p.is_dir()):
        if folder.name in IGNORED_DIRS or folder.name.startswith("."):
            continue
        for glb in sorted(folder.glob("*.glb")):
            category = folder.name
            asset_id = f"{category}--{glb.stem}"
            name, sku = _prettify(glb.stem, category)
            name = CATALOG.get("asset_overrides", {}).get(asset_id, {}).get("name", name)
            assets[asset_id] = {
                "id": asset_id,
                "name": name,
                "sku": sku,
                "category": category,
                "file_name": glb.name,
                "kicker": sku or glb.stem,
                "size_bytes": glb.stat().st_size,
                "default_true_size_m": CATALOG.get("asset_overrides", {}).get(asset_id, {}).get("default_true_size_m"),
                "path": glb,
            }
    return assets


def public(asset: dict) -> dict:
    out = {k: v for k, v in asset.items() if k != "path"}
    renders = sorted((RENDERS / asset["id"]).glob("*.png")) if (RENDERS / asset["id"]).exists() else []
    out["renders"] = [f"/api/assets/{asset['id']}/renders/{p.name}" for p in renders]
    out["thumbnail_url"] = out["renders"][0] if out["renders"] else None
    return out


def get_asset(asset_id: str) -> dict:
    asset = discover_assets().get(asset_id)
    if not asset:
        raise HTTPException(404, f"Unknown asset '{asset_id}'")
    return asset


def categories() -> list[dict]:
    assets = discover_assets().values()
    seen: dict[str, dict] = {}
    for a in assets:
        c = a["category"]
        meta = CATALOG["categories"].get(c, {})
        seen.setdefault(
            c,
            {
                "id": c,
                "label": meta.get("label", c.title()),
                "singular": meta.get("singular", c.rstrip("s").title()),
                "default_true_size_m": meta.get("default_true_size_m", 0.02),
                "size_hint": meta.get("size_hint", "Largest dimension"),
                "asset_count": 0,
            },
        )["asset_count"] += 1
    order = list(CATALOG["categories"])
    return sorted(seen.values(), key=lambda c: order.index(c["id"]) if c["id"] in order else len(order))


def model_images(category: str | None = None) -> list[dict]:
    out = []
    for m in CATALOG["model_images"]:
        if category and m["category"] != category:
            continue
        out.append({**{k: v for k, v in m.items() if k != "file"}, "url": f"/api/model-images/{m['id']}/image"})
    return out


@app.get("/api/health")
def health():
    return {"ok": True, "assets": len(discover_assets()), "generator_3d": "meshy" if meshy_client() else "mock",
            "generator_2d": "tryon" if tryon_config() else "mock"}


@app.get("/api/v1/tryon/status")
def tryon_status():
    """Whether the try-on API is configured and answering, without starting a (paid) job.
    Never returns the URL itself."""
    url = tryon_config()
    if not url:
        return {"configured": False, "reachable": None, "detail": "TRYON_API_URL is not set"}
    ok, detail = tryon.TryOnClient(url).probe()
    return {"configured": True, "reachable": ok, "detail": detail}


@app.get("/api/categories")
def list_categories():
    return categories()


@app.get("/api/assets")
def list_assets(category: str | None = None):
    return [public(a) for a in discover_assets().values() if not category or a["category"] == category]


@app.get("/api/assets/{asset_id}")
def asset_detail(asset_id: str):
    return public(get_asset(asset_id))


@app.get("/api/dev/assets/{asset_id}/source.glb")
def asset_source_file(asset_id: str):
    """Source GLB for the dev render tool only. The product flow gets GLBs from generation jobs."""
    require_dev_tools()
    asset = get_asset(asset_id)
    return FileResponse(asset["path"], media_type="model/gltf-binary", headers={"Cache-Control": "public, max-age=3600"})


class RenderUpload(BaseModel):
    images: list[str] = Field(..., description="data:image/png;base64 URLs, one per view")


@app.post("/api/assets/{asset_id}/renders")
def save_renders(asset_id: str, body: RenderUpload):
    """Cache reference renders produced in the browser from the GLB (three.js)."""
    require_dev_tools()
    get_asset(asset_id)
    folder = RENDERS / asset_id
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.png"):
        old.unlink()
    for i, data_url in enumerate(body.images[:8]):
        payload = data_url.split(",", 1)[-1]
        (folder / f"view-{i:02d}.png").write_bytes(base64.b64decode(payload))
    return public(get_asset(asset_id))


@app.get("/api/assets/{asset_id}/renders/{name}")
def get_render(asset_id: str, name: str):
    p = (RENDERS / asset_id / name).resolve()
    if not p.is_file() or RENDERS.resolve() not in p.parents:
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png")


@app.get("/api/model-images")
def list_model_images(category: str | None = None):
    return model_images(category)


@app.get("/api/model-images/{image_id}/image")
def model_image_file(image_id: str):
    m = next((m for m in CATALOG["model_images"] if m["id"] == image_id), None)
    if not m:
        raise HTTPException(404)
    return FileResponse(DATA_ROOT / m["file"])


# --------------------------------------------------------------------------- uploads & briefs

ALLOWED_UPLOAD = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".glb", ".gltf", ".obj", ".stl", ".step", ".stp", ".3dm", ".fbx"}
UPLOAD_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif", ".glb": "model/gltf-binary"}
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def _user(request: Request) -> str:
    return getattr(request.state, "user", None) or ""


def _owned(rec: dict | None, request: Request, missing: str) -> dict:
    """404 unless the record exists and belongs to the signed-in user (older records have no owner)."""
    if not rec or (rec.get("owner") and rec["owner"] != _user(request)):
        raise HTTPException(404, missing)
    return rec


def _image_ok(head: bytes, ext: str) -> bool:
    if ext == ".gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    return ext not in meshy.IMAGE_TYPES or tryon.sniff_mime(head) is not None


def upload_record(upload_id: str) -> dict | None:
    uid = re.sub(r"[^a-f0-9]", "", upload_id)
    if not uid:
        return None
    st = get_store()
    rec = st.get("upload", uid)
    if rec or not isinstance(st, LocalStore):
        return rec
    # an upload from before upload records existed (local files only)
    matches = sorted((STORAGE / "uploads").glob(f"{uid}.*"))
    if not matches:
        return None
    m = matches[0]
    return {"id": uid, "key": f"uploads/{m.name}", "file_name": m.name, "status": "ready",
            "size_bytes": m.stat().st_size, "content_type": UPLOAD_TYPES.get(m.suffix.lower(), "application/octet-stream")}


def _upload_view(rec: dict) -> dict:
    return {"id": rec["id"], "file_name": rec["file_name"], "size_bytes": rec["size_bytes"],
            "content_type": rec["content_type"], "url": f"/api/uploads/{rec['id']}"}


class UploadIn(BaseModel):
    file_name: str = Field(..., min_length=1, max_length=200)
    size_bytes: int = Field(..., gt=0)


@app.post("/api/uploads")
def start_upload(body: UploadIn, request: Request):
    """Step 1 of 2: where to send the file. Locally that is this API; deployed it is S3 directly,
    because a Lambda request may not exceed 6 MB."""
    ext = Path(body.file_name).suffix.lower()
    if ext not in ALLOWED_UPLOAD:
        raise HTTPException(415, f"Unsupported file type '{ext}'")
    if body.size_bytes > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"Files can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    uid = uuid.uuid4().hex[:12]
    key, ctype = f"uploads/{uid}{ext}", UPLOAD_TYPES.get(ext, "application/octet-stream")
    st = get_store()
    st.put("upload", uid, {"id": uid, "key": key, "file_name": body.file_name, "size_bytes": body.size_bytes,
                           "content_type": ctype, "owner": _user(request), "status": "pending", "created_at": time.time()})
    return {"id": uid, "upload": st.upload_target(key, ctype, MAX_UPLOAD_BYTES, uid)}


@app.post("/api/uploads/{upload_id}/content")
async def upload_content(upload_id: str, request: Request, file: UploadFile = File(...)):
    """Local storage only: receives the file. Deployed, the browser posts it to S3 instead."""
    st = get_store()
    if not isinstance(st, LocalStore):
        raise HTTPException(404)
    rec = _owned(st.get("upload", re.sub(r"[^a-f0-9]", "", upload_id)), request, "Unknown upload")
    if rec["status"] != "pending":
        raise HTTPException(409, "This upload is already complete")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large")
    st.save_upload(rec["key"], data)
    return {"ok": True}


@app.post("/api/uploads/{upload_id}/complete")
def finish_upload(upload_id: str, request: Request):
    """Step 2 of 2: check what arrived (size, and that an image really is one) and make it usable."""
    st = get_store()
    uid = re.sub(r"[^a-f0-9]", "", upload_id)
    rec = _owned(st.get("upload", uid), request, "Unknown upload")
    if rec["status"] == "ready":
        return _upload_view(rec)
    size = st.size(rec["key"])
    if not size:
        raise HTTPException(409, "The file did not arrive. Upload it again.")
    if size > MAX_UPLOAD_BYTES or not _image_ok(st.head_bytes(rec["key"], 16), Path(rec["key"]).suffix.lower()):
        raise HTTPException(415, "That file is not a valid image of its type, or is too large.")
    rec = st.update("upload", uid, lambda r: {**r, "status": "ready", "size_bytes": size} if r else None)
    return _upload_view(rec)


@app.get("/api/uploads/{upload_id}")
def get_upload(upload_id: str, request: Request):
    rec = _owned(upload_record(upload_id), request, "Unknown upload")
    if rec.get("status") != "ready":
        raise HTTPException(404, "Unknown upload")
    return get_store().serve(rec["key"], rec.get("content_type") or "application/octet-stream")


Source = Literal["image", "sketch", "cad"]


class Brief(BaseModel):
    asset_id: str
    product_id: str = Field(..., min_length=1, max_length=64)
    source: Source
    input_upload_ids: list[str] = Field(default_factory=list, max_length=12)
    input_render_urls: list[str] = Field(default_factory=list, max_length=12, description="Reference renders chosen as example inputs")
    category: str
    true_size_m: float = Field(..., gt=0, lt=1)
    description: str = Field("", max_length=2000)


@app.post("/api/briefs")
def create_brief(brief: Brief, request: Request):
    get_asset(brief.asset_id)
    if brief.category not in {c["id"] for c in categories()}:
        raise HTTPException(422, f"Unknown category '{brief.category}'")
    if not brief.input_upload_ids and not brief.input_render_urls:
        raise HTTPException(422, "Add at least one input image or reference render")
    for uid in brief.input_upload_ids:
        rec = _owned(upload_record(uid), request, f"Unknown upload '{uid}'")
        if rec.get("status") != "ready":
            raise HTTPException(409, f"Upload '{uid}' has not finished")
    brief_id = f"brf_{uuid.uuid4().hex[:10]}"
    record = {"id": brief_id, "created_at": time.time(), **brief.model_dump(), "owner": _user(request)}
    get_store().put("brief", brief_id, record)
    return record


@app.get("/api/briefs/{brief_id}")
def get_brief(brief_id: str, request: Request):
    return _owned(get_store().get("brief", brief_id), request, "Unknown brief")


# --------------------------------------------------------------------------- generator selection


def meshy_client() -> meshy.MeshyClient | None:
    """Meshy client when MESHY_API_KEY is set (config.py: read per call, so a new key needs no restart)."""
    key, base, _ = meshy.config_from_env(config.values("MESHY_API_KEY", "MESHY_BASE_URL", "MESHY_POLL_SECONDS"))
    return meshy.MeshyClient(key, base) if key else None


def tryon_config() -> str:
    """The try-on API's base URL (TRYON_API_URL), or '' when 2D -> 2D uses saved results."""
    return config.get("TRYON_API_URL")


def brief_input_images(brief: dict) -> list[tuple[Path, dict]]:
    """(local file, reference) for each image behind a brief, in order: uploads first, then chosen
    reference renders. Meshy reads the first as the front view. CAD uploads are skipped."""
    out: list[tuple[Path, dict]] = []
    for uid in brief["input_upload_ids"]:
        rec = upload_record(uid)
        if rec and rec.get("status") == "ready" and Path(rec["key"]).suffix.lower() in meshy.IMAGE_TYPES:
            p = get_store().fetch(rec["key"])
            if p:
                out.append((p, {"store": rec["key"]}))
    for url in brief["input_render_urls"]:
        m = re.fullmatch(r"/api/assets/([^/]+)/renders/([^/?#]+)", url)
        if m:
            p = (RENDERS / m.group(1) / m.group(2)).resolve()
            if p.is_file() and RENDERS.resolve() in p.parents:
                out.append((p, {"render": f"{m.group(1)}/{m.group(2)}"}))
    return out[: meshy.MAX_IMAGES]


MESHY_HTTP = {
    401: (502, "Meshy rejected the API key (401). Check MESHY_API_KEY in the backend settings."),
    402: (402, "Meshy: not enough credits, or the plan does not include API access (402)."),
    403: (502, "Meshy refused the request (403): {msg}"),
    429: (429, "Meshy is rate limiting or at its concurrent-task limit (429): {msg}"),
    0: (502, "{msg}"),
}


def start_meshy_job(brief: dict, client: meshy.MeshyClient, user: str) -> dict:
    images = brief_input_images(brief)
    if not images:
        raise HTTPException(422, "Meshy needs at least one .jpg, .png or .webp input image (CAD files are not sent).")
    try:
        uris = [meshy.image_data_uri(p) for p, _ in images]
    except ValueError as e:
        raise HTTPException(422, str(e))
    slot = quota.reserve(user, "3d")
    try:
        task_id = client.create_multi_image_to_3d(uris)
    except meshy.MeshyError as e:
        quota.release(slot)
        status, tmpl = MESHY_HTTP.get(e.status, (502 if e.status >= 500 else 422, "Meshy: {msg} ({status})"))
        raise HTTPException(status, tmpl.format(msg=e.message, status=e.status))
    except Exception:
        quota.release(slot)
        raise
    job_id = f"gen_{uuid.uuid4().hex[:12]}"
    now = time.time()
    job = {
        "id": job_id,
        "type": "image_to_3d",
        "provider": "meshy",
        "brief_id": brief["id"],
        "owner": user,
        "quota_slot": slot,
        "charged": True,  # Meshy bills when the task is created
        "created_at": now,
        "updated_at": now,
        "meshy_task_id": task_id,
        "status": "queued",
        "stage": meshy.STAGES[1],
        "stage_index": 1,
        "progress": 0.02,
        "error": None,
        "input": _job_input(brief, {"images_sent": len(uris), "ai_model": meshy.DEFAULT_OPTIONS["ai_model"]}),
        "output": {"format": "glb", "true_size_m": brief["true_size_m"], "preview_images": [], "file_size_bytes": 0},
    }
    jobs.save(job)
    return _job_view(job)


# --------------------------------------------------------------------------- mock generation API

STAGES = {
    "image_to_3d": [
        (0.0, "Queued"),
        (0.6, "Preprocessing inputs"),
        (1.8, "Reconstructing geometry"),
        (3.6, "Baking PBR materials"),
        (5.0, "Calibrating to true size"),
        (6.0, "Packaging GLB"),
    ],
    "image_to_image": [
        (0.0, "Queued"),
        (0.5, "Segmenting model image"),
        (1.5, "Estimating pose & scale"),
        (2.8, "Compositing jewellery"),
        (3.8, "Relighting & blending"),
    ],
}
DURATION = {"image_to_3d": 7.0, "image_to_image": 4.8}


class ThreeDRequest(BaseModel):
    brief_id: str


class TwoDRequest(BaseModel):
    brief_id: str
    model_image_id: str


def find_output(model_image_id: str, asset_id: str | None) -> dict | None:
    """Pre-saved 2D->2D result for a model image: an exact asset match wins over a '*' fallback."""
    candidates = [
        o for o in CATALOG["outputs"]
        if o["model_image"] == model_image_id and (DATA_ROOT / o["file"]).exists()
    ]
    exact = next((o for o in candidates if asset_id and o["asset"] == asset_id), None)
    return exact or next((o for o in candidates if o["asset"] == "*"), None)


class MockGenerator:
    """Stands in for the real generation service. Resolves outputs from local fixtures."""

    def image_to_3d(self, brief: dict) -> dict:
        asset = get_asset(brief["asset_id"])
        p = public(asset)
        return {
            "format": "glb",
            "true_size_m": brief["true_size_m"],
            "preview_images": p["renders"],
            "file_size_bytes": asset["size_bytes"],
        }

    def image_to_image(self, brief: dict, model_image_id: str) -> dict:
        model = next((m for m in CATALOG["model_images"] if m["id"] == model_image_id), None)
        if not model:
            raise HTTPException(404, f"Unknown model image '{model_image_id}'")
        if model["category"] != brief["category"]:
            raise HTTPException(422, f"Model image is for {model['category']}, brief is {brief['category']}")
        out = find_output(model_image_id, brief["asset_id"])
        if not out:
            raise HTTPException(409, "No reference output is registered for this model image yet")
        return {
            "image_url": f"/api/outputs/{model_image_id}?asset={brief['asset_id']}",
            "model_image_url": f"/api/model-images/{model_image_id}/image",
            "synthetic_fixture": out.get("synthetic", False),
        }


generator = MockGenerator()


MESHY_EXPECTED_S = 90  # median for meshy-7.1 with textures is ~85 s (Meshy task-lifecycle docs)


def _meshy_view(job: dict) -> dict:
    done = job["status"] in ("succeeded", "failed")
    elapsed = time.time() - job["created_at"]
    stage_index = job.get("stage_index", 1)
    return {
        "id": job["id"],
        "type": job["type"],
        "provider": "meshy",
        "brief_id": job["brief_id"],
        "created_at": job["created_at"],
        "status": job["status"],
        "progress": job["progress"],
        # `stage` is one of `stages` so the step list highlights; `stage_detail` adds queue position etc.
        "stage": meshy.STAGES[min(stage_index, len(meshy.STAGES) - 1)] if not done else job["stage"],
        "stage_detail": job["stage"],
        "stages": meshy.STAGES,
        "eta_seconds": 0 if done else max(5, round(MESHY_EXPECTED_S - elapsed)),
        "error": job.get("error"),
        "meshy_task_id": job["meshy_task_id"],
        "input": job["input"],
        "output": job["output"] if job["status"] == "succeeded" else None,
    }


def _job_view(job: dict) -> dict:
    if job.get("provider") == "meshy":
        return _meshy_view(job)
    if job.get("provider") == "tryon":
        return _tryon_view(job)
    elapsed = time.time() - job["created_at"]
    kind = job["type"]
    duration = DURATION[kind]
    stages = STAGES[kind]
    stage = [label for t, label in stages if elapsed >= t][-1]
    done = elapsed >= duration
    view = {
        "id": job["id"],
        "type": kind,
        "brief_id": job["brief_id"],
        "created_at": job["created_at"],
        "status": "succeeded" if done else ("queued" if elapsed < stages[1][0] else "running"),
        "progress": 1.0 if done else round(min(elapsed / duration, 0.99), 3),
        "stage": "Complete" if done else stage,
        "stages": [label for _, label in stages[1:]],
        "eta_seconds": 0 if done else round(duration - elapsed, 1),
        "provider": "mock",
        "error": None,
        "input": job["input"],
        "output": job["output"] if done else None,
    }
    return view


def _job_input(brief: dict, extra: dict | None = None) -> dict:
    return {
        "product_id": brief["product_id"],
        "source": brief["source"],
        "category": brief["category"],
        "true_size_m": brief["true_size_m"],
        "description": brief["description"],
        "input_count": len(brief["input_upload_ids"]) + len(brief["input_render_urls"]),
        **(extra or {}),
    }


def _create_job(kind: str, brief: dict, output: dict, extra_input: dict | None = None, owner: str = "") -> dict:
    job_id = f"gen_{uuid.uuid4().hex[:12]}"
    if kind == "image_to_3d":
        output["glb_url"] = f"/api/v1/generations/{job_id}/output.glb"
    job = {
        "id": job_id,
        "type": kind,
        "brief_id": brief["id"],
        "owner": owner,
        "created_at": time.time(),
        "input": _job_input(brief, extra_input),
        "output": output,
    }
    jobs.save(job)
    return _job_view(job)


def _brief_or_404(brief_id: str, request: Request) -> dict:
    return _owned(get_store().get("brief", brief_id), request, f"Unknown brief '{brief_id}'")


@app.post("/api/v1/generations/image-to-3d", status_code=202)
def create_image_to_3d(req: ThreeDRequest, request: Request):
    brief = _brief_or_404(req.brief_id, request)
    client = meshy_client()
    if client:
        return start_meshy_job(brief, client, _user(request))
    return _create_job("image_to_3d", brief, generator.image_to_3d(brief), owner=_user(request))


def tryon_person_photo(model_image_id: str, category: str, request: Request) -> tuple[dict, str]:
    """(reference, url) of the model photo: a saved model shot, or the user's own upload (`upload:<id>`)."""
    if model_image_id.startswith("upload:"):
        gone = "That uploaded model photo no longer exists. Upload it again."
        rec = _owned(upload_record(model_image_id.split(":", 1)[1]), request, gone)
        if rec.get("status") != "ready":
            raise HTTPException(404, gone)
        return {"store": rec["key"]}, f"/api/uploads/{rec['id']}"
    model = next((m for m in CATALOG["model_images"] if m["id"] == model_image_id), None)
    if not model:
        raise HTTPException(404, f"Unknown model image '{model_image_id}'")
    if model["category"] != category:
        raise HTTPException(422, f"Model image is for {model['category']}, brief is {category}")
    return {"data": model["file"]}, f"/api/model-images/{model_image_id}/image"


def start_tryon_job(brief: dict, model_image_id: str, request: Request) -> dict:
    jewelry_type = tryon.JEWELRY_TYPE.get(brief["category"])
    if not jewelry_type:
        raise HTTPException(422, f"The try-on service has no jewellery type for '{brief['category']}'")
    person_ref, person_url = tryon_person_photo(model_image_id, brief["category"], request)
    images = brief_input_images(brief)
    if not images:
        raise HTTPException(422, "Place on model needs a product photo: the brief has no .jpg, .png or .webp input.")
    try:  # check both photos now, so a bad file is refused before anything is paid for
        tryon.read_photo(jobs.resolve_ref(person_ref), "model")
        tryon.read_photo(images[0][0], "product")
    except tryon.TryOnError as e:
        raise HTTPException(e.status or 422, e.message)
    user = _user(request)
    slot = quota.reserve(user, "2d")
    job_id = f"gen_{uuid.uuid4().hex[:12]}"
    now = time.time()
    job = {
        "id": job_id,
        "type": "image_to_image",
        "provider": "tryon",
        "brief_id": brief["id"],
        "owner": user,
        "quota_slot": slot,
        "charged": False,  # becomes True once the service has started (and billed) the image
        "created_at": now,
        "updated_at": now,
        "tryon_job_id": None,
        "photos": {"person": person_ref, "jewelry": images[0][1]},  # server-side only
        "status": "queued",
        "stage": tryon.STAGES[0],
        "stage_index": 0,
        "progress": 0.02,
        "error": None,
        "input": _job_input(brief, {"model_image_id": model_image_id, "jewelry_type": jewelry_type,
                                    "product_photo": images[0][0].name, "size": tryon.SIZE, "quality": tryon.QUALITY}),
        "output": {"image_url": None, "model_image_url": person_url, "synthetic_fixture": False},
    }
    jobs.save(job)
    jobs.start_task(job_id, "submit_tryon")
    return _job_view(jobs.get(job_id) or job)


TRYON_EXPECTED_S = 75


def _tryon_view(job: dict) -> dict:
    done = job["status"] in ("succeeded", "failed")
    stage_index = job.get("stage_index", 0)
    return {
        "id": job["id"],
        "type": job["type"],
        "provider": "tryon",
        "brief_id": job["brief_id"],
        "created_at": job["created_at"],
        "status": job["status"],
        "progress": job["progress"],
        "stage": tryon.STAGES[min(stage_index, len(tryon.STAGES) - 1)] if not done else job["stage"],
        "stage_detail": job["stage"],
        "stages": tryon.STAGES,
        "eta_seconds": 0 if done else max(5, round(TRYON_EXPECTED_S - (time.time() - job["created_at"]))),
        "error": job.get("error"),
        "provider_job_id": job.get("tryon_job_id"),
        "input": job["input"],
        "output": job["output"] if job["status"] == "succeeded" else None,
    }


def _job(job_id: str, request: Request, advance: bool = False) -> dict:
    job = _owned(jobs.get(job_id), request, f"Unknown job '{job_id}'")
    return (jobs.advance(job_id) or job) if advance else job


def _finished(job_id: str, request: Request, provider: str) -> dict:
    job = _job(job_id, request)
    if job.get("provider") != provider or job["status"] != "succeeded":
        raise HTTPException(404, "No finished result with that id")
    return job


@app.get("/api/v1/generations/{job_id}/result.png")
def tryon_result(job_id: str, request: Request):
    """The try-on result, cut to the frame it shares with the model photo."""
    _finished(job_id, request, "tryon")
    return get_store().serve(f"edits/{job_id}/result.png", "image/png")


@app.get("/api/v1/generations/{job_id}/before.png")
def tryon_before(job_id: str, request: Request):
    """The model photo, cut and scaled to match result.png pixel for pixel."""
    job = _finished(job_id, request, "tryon")
    if not job["output"].get("before_url"):
        raise HTTPException(404, "before.png is not available for this job")
    return get_store().serve(f"edits/{job_id}/before.png", "image/png")


@app.get("/api/v1/generations/{job_id}/result_raw.png")
def tryon_result_raw(job_id: str, request: Request):
    """The image exactly as the try-on API returned it."""
    _finished(job_id, request, "tryon")
    return get_store().serve(f"edits/{job_id}/result_raw.png", "image/png")


@app.post("/api/v1/generations/image-to-image", status_code=202)
def create_image_to_image(req: TwoDRequest, request: Request):
    brief = _brief_or_404(req.brief_id, request)
    if tryon_config():
        return start_tryon_job(brief, req.model_image_id, request)
    if req.model_image_id.startswith("upload:"):
        raise HTTPException(409, "Placing on your own photo needs the try-on API (TRYON_API_URL is not set).")
    output = generator.image_to_image(brief, req.model_image_id)
    return _create_job("image_to_image", brief, output, {"model_image_id": req.model_image_id}, owner=_user(request))


@app.get("/api/v1/generations/{job_id}")
def get_generation(job_id: str, request: Request):
    """Job status. Polling this is also what moves a paid job forward (see jobs.py)."""
    return _job_view(_job(job_id, request, advance=True))


@app.get("/api/v1/generations/{job_id}/output.glb")
def generation_glb(job_id: str, request: Request):
    """The generated model. Only available once the 2D->3D job has succeeded."""
    job = _job(job_id, request)
    if job["type"] != "image_to_3d":
        raise HTTPException(404, f"Unknown 3D job '{job_id}'")
    if _job_view(job)["status"] != "succeeded":
        raise HTTPException(409, "Generation still running")
    if job.get("provider") == "meshy":
        return get_store().serve(f"generations/{job_id}/model.glb", "model/gltf-binary")
    asset = get_asset(_brief_or_404(job["brief_id"], request)["asset_id"])
    return FileResponse(asset["path"], media_type="model/gltf-binary", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/v1/generations/{job_id}/output_raw.glb")
def generation_raw_glb(job_id: str, request: Request):
    """Meshy's GLB exactly as downloaded, without try-on markers."""
    _finished(job_id, request, "meshy")
    st = get_store()
    key = f"generations/{job_id}/model_raw.glb"
    return st.serve(key if st.exists(key) else f"generations/{job_id}/model.glb", "model/gltf-binary")


@app.post("/api/v1/generations/{job_id}/markers")
def regenerate_markers(job_id: str, request: Request):
    """(Re)generate try-on markers for a finished Meshy job, e.g. one made before this step existed."""
    job = _finished(job_id, request, "meshy")
    st = get_store()
    prefix = f"generations/{job_id}"
    folder = st.workdir(prefix)
    if not st.fetch(f"{prefix}/model_raw.glb") and not st.fetch(f"{prefix}/model.glb"):
        raise HTTPException(404, "The model file for this job is missing")
    report = jobs.add_markers(job, folder)
    st.commit(prefix, ["model.glb", "model_raw.glb"])
    out = {**job["output"], "markers": report, "file_size_bytes": (folder / "model.glb").stat().st_size,
           # new URL so browsers don't keep the cached unmarked file
           "glb_url": f"/api/v1/generations/{job_id}/output.glb?v={int(time.time())}"}
    return _job_view(jobs.patch(job_id, output=out))


@app.get("/api/v1/generations/{job_id}/output.usdz")
def generation_usdz(job_id: str, request: Request):
    _finished(job_id, request, "meshy")
    return get_store().serve(f"generations/{job_id}/model.usdz", "model/vnd.usdz+zip")


@app.get("/api/v1/generations/{job_id}/thumbnail.png")
def generation_thumbnail(job_id: str, request: Request):
    job = _job(job_id, request)
    if job.get("provider") != "meshy" or not job["output"].get("thumbnail_url"):
        raise HTTPException(404)
    return get_store().serve(f"generations/{job_id}/thumbnail.png", "image/png")


@app.post("/events")
async def worker_event(request: Request):
    """Async worker invocations. On Lambda the Web Adapter delivers each asynchronous invoke here;
    only a payload signed with WORKER_SECRET is run."""
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not jobs.verify(payload):
        raise HTTPException(403)
    await run_in_threadpool(jobs.run_task, payload["task"], payload["job_id"])
    return {"ok": True}


@app.on_event("startup")
def start_background() -> None:
    """Locally, keep jobs moving with no page open. (On Lambda, polling moves them.)"""
    jobs.start_ticker()


@app.get("/api/outputs/{model_image_id}")
def output_file(model_image_id: str, asset: str | None = None):
    out = find_output(model_image_id, asset)
    if not out:
        raise HTTPException(404)
    return FileResponse(DATA_ROOT / out["file"])


if _cors_origins():
    app.add_middleware(CORSMiddleware, allow_origins=_cors_origins(), allow_credentials=True,
                       allow_methods=["GET", "POST"], allow_headers=["content-type", auth.CSRF_HEADER])
