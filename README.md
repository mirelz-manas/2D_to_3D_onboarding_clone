# Atelier: jewellery asset studio

A prototype that turns jewellery photos into true-to-scale 3D models and on-model images, and lets you try a piece on live through your camera.

- **2D → 3D:** reference photos go to [Meshy](https://docs.meshy.ai). The returned GLB gets try-on markers and opens in a 360° viewer.
- **2D → 2D:** places the piece on a model photo (a catalogue photo or your own) through a try-on image API, with a before/after slider.
- **Live try-on:** MediaPipe hand and face tracking puts the 3D ring or earring on your webcam feed. Capture a frame and save it as a PNG.
- **Sign-in and limits:** username and password login, with a per-user daily limit on paid jobs.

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

Create a login. The password is written to `backend/secrets/<name>.password.txt` and never printed:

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

## Layout

```
backend/    FastAPI app: auth, jobs, storage (local files or DynamoDB + S3), Meshy and try-on clients
frontend/   React UI, 360° viewer, live try-on
rings/, earrings/   catalogue GLBs     *.jpg/*.png at the root: model photos and saved mock outputs
```

All settings are listed in `backend/.env.example`. To deploy on AWS Lambda, see [DEPLOY.md](DEPLOY.md).
