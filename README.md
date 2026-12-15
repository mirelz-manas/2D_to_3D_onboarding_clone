# Atelier: jewellery asset studio

A prototype that turns jewellery photos into true-to-scale 3D models and on-model images, and lets you try a piece on live through your camera.

- **2D → 3D:** reference photos go to [Meshy](https://docs.meshy.ai). The returned GLB gets try-on markers and opens in a 360° viewer.
- **2D → 2D:** places the piece on a model photo (a catalogue photo or your own) through a try-on image API, with a before/after slider.
- **Live try-on:** MediaPipe hand and face tracking puts the 3D ring or earring on your webcam feed. Capture a frame and save it as a PNG.
- **Sign-in:** username and password login with "Remember me". Optional per-user daily limits on paid jobs (off by default).

**Live deployment:** AWS Lambda behind CloudFront: https://d1y4s1ak0noi6j.cloudfront.net (login required). See [DEPLOY.md](DEPLOY.md).

**Stack:** FastAPI (Python) backend · React + TypeScript + Vite frontend · three.js · MediaPipe.

## Run locally

Needs Python 3.11+ (tested on 3.14), Node 20+, and [Git LFS](https://git-lfs.com) (the ring models are stored with it).

```bash
git lfs pull
python3 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
npm --prefix frontend install
```

Optional: copy `backend/.env.example` to `backend/.env` and add `MESHY_API_KEY` / `TRYON_API_URL`. Without them, both
tasks return saved mock results, so the app runs with no paid calls.

Create a login. The password is written to `backend/secrets/<name>.password.txt` (git-ignored) and never printed:

```bash
cd backend && .venv/bin/python manage_users.py add <name> && cd ..
```

Start the two servers, then open http://localhost:5173:

```bash
backend/.venv/bin/uvicorn app:app --app-dir backend --port 8000
```

```bash
npm --prefix frontend run dev -- --port 5173
```

Locally, data (users, jobs, uploads, generated models) lives in `backend/storage/` (git-ignored).

## Settings

All settings are listed in `backend/.env.example`. Useful ones:

- `MESHY_API_KEY`, `TRYON_API_URL`: the paid providers. Unset = saved mock results.
- `QUOTA_3D_PER_DAY`, `QUOTA_2D_PER_DAY`: optional paid jobs per user per UTC day. Unset = no limit.
- `COOKIE_SECURE=1` behind HTTPS; `DEV_TOOLS=0` to hide developer routes.

## Deploying changes

With the deployment's settings file (`3d_onboarding_clone-deploy.sh`, kept only on the deploying machine):

```bash
deploy/update-frontend.sh    # after changing frontend/
```

```bash
deploy/update-backend.sh     # after changing backend/ (or the catalogue); prints a rollback command
```

Settings, users, logs, rollbacks and the first-time setup are in [DEPLOY.md](DEPLOY.md).

## Layout

```
backend/            FastAPI app: auth, jobs, storage (local files or DynamoDB + S3), Meshy and try-on clients
  dev/              fake Meshy and try-on servers for testing without paid calls
frontend/           React UI, 360° viewer, live try-on
deploy/             update scripts, settings tool, CloudFront route function
Dockerfile          the Lambda image (AWS Lambda Web Adapter + uvicorn)
rings/, earrings/   catalogue GLBs (Git LFS)
*.jpg, *.png        model photos and saved mock outputs
```
