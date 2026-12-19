# TSG Inter IIT Submission Validator

Internal submission auditing platform built for the **Technology Students' Gymkhana (TSG), IIT Kharagpur** to automate verification for the **Inter IIT Cultural Meet 9.0 Digital Arts Cup**.

This repository runs and deploys **completely without Docker**:

- **Frontend (`frontend/`)**: Static React 18 + Vite + TypeScript SPA, ready to deploy directly to **Vercel** (`vercel.json`) or **Netlify** (`netlify.toml`).
- **Backend (`backend/`)**: Native Python 3.12 + FastAPI API and multi-stage processing pipeline with built-in asynchronous background workers (`TASK_QUEUE_MODE=local`), portable SQLite (local dev) or PostgreSQL (production) database support, and optional Redis/RQ scaling (`TASK_QUEUE_MODE=redis`). Ready for native non-Docker backend hosting via **Nixpacks** (`nixpacks.toml` on Railway/Coolify) or any Python-capable Linux host/VPS.

---

## 1. Architecture & Pipeline Overview

The validator audits submissions across five Digital Arts Cup competitions:

- **Photoshop Battle** (`photoshop_battle` -> `PSB`)
- **Design Marathon** (`design_marathon` -> `DM`)
- **Online 3D Animation** (`3d_animation_competition` -> `O3DA`)
- **3D Sculpting** (`3d_sculpting_battle` -> `3DS`)
- **Online Graphic Design** (`graphic_design_competition` -> `OGD`)

Each submission flows automatically through four chained asynchronous stages:

1. **Stage 1 — Ingestion, Format Inspection & Conversion**: Safe ZIP/multi-file/folder ingestion (preserving immutable originals), magic-byte signature verification (`libmagic`), Pillow image conversion, FFmpeg video/audio conversion, and headless LibreOffice document-to-PDF conversion.
2. **Stage 2 — Naming Convention & Image Source Discovery**: Official `<IIT_CODE>_<EVENT_CODE>_<ORIGINAL_FILENAME>` validation/renaming, embedded image extraction (PDF, DOCX, PPTX, ODT, PSD, `.blend`, `.kra`, `.ai`), perceptual hash deduplication, and reverse-image source discovery via the **Copyseeker API** (with optional Google Vision / TinEye adapters).
3. **Stage 5 — Multimodal AI-Generation Assessment**: File-specific local forensic analysis across images, video frames (FFmpeg/FFprobe), 3D `.blend` files, PSD layers, documents, and code, plus opt-in external/local ML detectors.
4. **Itch 6 & Itch 7 — Rule-Based Compliance Evaluation & Organizer Evidence**: Centralized YAML rulebook evaluation across 86 rules, organizer evidence & timestamp reconciliation, human review audit logs, and downloadable JSON + ReportLab PDF compliance reports.

### Why Frontend and Backend Deploy Separately

| Component | Target Platform | Reason |
| --- | --- | --- |
| **Frontend SPA** (`frontend/`) | **Vercel** or **Netlify** | Pure static build (`frontend/dist`) with SPA fallback routing (`vercel.json` / `netlify.toml`). |
| **Backend API + Pipeline** (`backend/`) | **Railway (Nixpacks)**, **Render**, **Fly.io**, or **Linux VPS** (no Docker) | Submissions can be up to **250 MB**, require **FFmpeg/FFprobe**, **LibreOffice**, and **libmagic** binaries, need **persistent filesystem storage** across stages/downloads, and execute multi-minute background jobs — all of which exceed Vercel/Netlify serverless limits (4.5–6 MB body cap, 10–60 s timeout, ephemeral read-only filesystem). |
| **Production Database** | **Neon**, **Supabase**, or **Railway PostgreSQL** | Free-tier managed PostgreSQL via `DATABASE_URL` (local dev defaults to zero-setup SQLite). |

---

## 2. Prerequisites (Local Development Without Docker)

- **Python 3.12+** with `venv` and `pip`
- **Node.js 20+** and **npm**
- **GNU Make** (optional, for shortcut commands)
- **Native Media & Inspection System Tools** (required for full Stage 1 / Stage 5 / Evidence media features):
  - `ffmpeg` and `ffprobe` (video/audio inspection, conversion, and video frame extraction)
  - `libreoffice` / `soffice` (headless DOCX/DOC/ODT/RTF/TXT -> PDF conversion)
  - `libmagic` (binary file signature detection via `python-magic`)

### Installing System Tools

**Ubuntu / Debian:**

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg libreoffice-writer-nogui libmagic1
```

**macOS (Homebrew):**

```bash
brew install python@3.12 node ffmpeg libmagic
brew install --cask libreoffice
```

> If `ffmpeg`, `ffprobe`, or `soffice` are installed in non-standard paths, set `FFMPEG_BINARY`, `FFPROBE_BINARY`, or `LIBREOFFICE_BINARY` in `.env`.

---

## 3. Local Setup & Development Workflow

### Quick Start

```bash
# 1. Clone the repository
git clone <your-repo-url>
cd iicm_validation

# 2. Create .env and install backend (.venv) + frontend (node_modules) dependencies
make install

# 3. (Optional) Add your Copyseeker API key in .env
#    COPYSEEKER_API_KEY=<your-key>

# 4. Run both backend and frontend concurrently (zero external DB/Redis needed)
make dev
```

Once running:

- **Frontend Dashboard:** `http://localhost:5173`
- **Backend API:** `http://localhost:8000`
- **Swagger / OpenAPI Docs:** `http://localhost:8000/docs`
- **System Health Endpoint:** `http://localhost:8000/api/v1/health`

### Individual Commands

| Task | Makefile Command | Manual Command (without Make) |
| --- | --- | --- |
| Copy env template | `make env` | `cp .env.example .env` |
| Install all deps | `make install` | `python3 -m venv backend/.venv && backend/.venv/bin/pip install -r backend/requirements.txt && (cd frontend && npm install)` |
| Start complete app | `make dev` | `./scripts/dev.sh` |
| Start backend only | `make dev-backend` | `cd backend && .venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000` |
| Start frontend only | `make dev-frontend` | `cd frontend && npm run dev` |
| Start RQ worker (only if `TASK_QUEUE_MODE=redis`) | `make worker` | `cd backend && .venv/bin/python -m app.workers.run_worker` |
| Production build check | `make build` | `(cd frontend && npm run build) && (cd backend && .venv/bin/python -c "from app.main import app; print(app.title)")` |
| Run all tests | `make test` | `(cd backend && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/pytest -v) && (cd frontend && npm run lint && npm test)` |
| Run backend tests | `make test-backend` | `cd backend && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/pytest -v` |
| Run frontend tests | `make test-frontend` | `cd frontend && npm run lint && npm test` |

---

## 4. Environment Variable Configuration

All variables are documented in [`.env.example`](.env.example). Never commit `.env` or expose backend API keys with a `VITE_` prefix.

### Core & Deployment Variables

| Variable | Scope | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `VITE_API_BASE_URL` | **Frontend** (Vercel / Netlify) | Yes (prod) | `http://localhost:8000` (dev only) | Public HTTPS URL of your deployed FastAPI backend (no trailing slash). |
| `CORS_ORIGINS` | **Backend** | Yes (prod) | `http://localhost:5173,http://127.0.0.1:5173` | Comma-separated allowed frontend origins (include your Vercel/Netlify URL). |
| `CORS_ORIGIN_REGEX` | **Backend** | Optional | *(empty)* | Optional regex for preview deployments, e.g. `^https://.*\.(vercel\.app\|netlify\.app)$`. |
| `DATABASE_URL` | **Backend** | Recommended (prod) | `sqlite:///./storage/validator.db` | PostgreSQL URI (`postgresql://...` or `postgres://...`, auto-normalized) or SQLite URI. |
| `STORAGE_ROOT` | **Backend** | Recommended (prod) | `./storage` | Directory for `uploads`, `processed`, `reports`, `temp`, and `evidence`. Point to a persistent volume in production. |
| `TASK_QUEUE_MODE` | **Backend** | Optional | `local` | `local` (in-process thread pool, no Redis needed) or `redis` (external Redis + standalone RQ worker). |
| `LOCAL_WORKER_CONCURRENCY` | **Backend** | Optional | `2` | Worker thread count when `TASK_QUEUE_MODE=local`. |
| `REDIS_URL` | **Backend** | Only if `TASK_QUEUE_MODE=redis` | *(empty)* | Managed Redis connection URL (e.g. Upstash / Railway Redis). |
| `BACKEND_PORT` / `PORT` | **Backend** | Optional | `8000` | Port Uvicorn binds to (`PORT` is auto-injected by Railway/Render). |
| `APP_ENV` | **Backend** | Optional | `development` | Set to `production` on deployed hosts. |

### External Integrations & Processing Variables (Backend Only — Never Expose to Frontend)

| Variable | Default | Description |
| --- | --- | --- |
| `REVERSE_IMAGE_SEARCH_PROVIDER` | `copyseeker` | Active Stage 2 reverse-image provider (`copyseeker`, `google_vision`, `tineye`, `none`). |
| `COPYSEEKER_API_KEY` | *(empty)* | Private Copyseeker API key (`X-API-Key` header). Required for live Copyseeker reverse-image search. |
| `GOOGLE_VISION_API_KEY` | *(empty)* | Optional inactive adapter key if switching provider to `google_vision`. |
| `TINEYE_API_KEY` | *(empty)* | Optional inactive adapter key if switching provider to `tineye`. |
| `AI_ASSESSMENT_EXTERNAL_ENABLED` | `false` | Privacy guard: keeps all submission files local unless explicitly set to `true`. |
| `AI_ASSESSMENT_EXTERNAL_PROVIDER` | `none` | Optional Stage 5 detector (`none`, `sightengine`, `hive`, `local_ml`). |
| `SIGHTENGINE_API_USER` / `SIGHTENGINE_API_SECRET` | *(empty)* | Credentials when `AI_ASSESSMENT_EXTERNAL_PROVIDER=sightengine`. |
| `HIVE_API_KEY` | *(empty)* | API key when `AI_ASSESSMENT_EXTERNAL_PROVIDER=hive`. |
| `AI_ASSESSMENT_LOCAL_ML_ENDPOINT` | *(empty)* | Self-hosted HTTP ML inference endpoint when using `local_ml`. |
| `IIT_CODE` / `TEMPORARY_IIT_CODE` / `TEMPORARY_IIT_CODE_COMPETITIONS` / `COMPETITION_IIT_CODES` | `47` / `37` / `design_marathon` / *(empty)* | Stage 2 official naming convention IIT code settings. |
| `FFMPEG_BINARY` / `FFPROBE_BINARY` / `LIBREOFFICE_BINARY` | *(auto)* | Optional explicit paths to system binaries if not on `PATH`. |
| `MAX_UPLOAD_SIZE_MB` / `STORAGE_LIMIT_MB` | `250` / `5120` | Upload and total disk storage caps. |

---

## 5. Deploying the Frontend on Vercel

The repository includes a root [`vercel.json`](vercel.json) pre-configured to install/build `frontend/`, publish `frontend/dist`, and handle SPA fallback routing.

1. Push this repository to GitHub (or GitLab / Bitbucket).
2. Open the **Vercel Dashboard** -> **Add New...** -> **Project** -> import your repository.
3. Leave **Root Directory** as the repository root (`.`) — `vercel.json` automatically runs:
   - Install Command: `cd frontend && npm install`
   - Build Command: `cd frontend && npm run build`
   - Output Directory: `frontend/dist`
4. Under **Environment Variables**, add:
   - `VITE_API_BASE_URL` = `https://<your-deployed-backend-domain>` (no trailing slash).
5. Click **Deploy**.
6. Once Vercel assigns your production domain (e.g. `https://iicm-validator.vercel.app`), add that exact origin to `CORS_ORIGINS` on your backend host (and optionally set `CORS_ORIGIN_REGEX=^https://.*\.vercel\.app$` for preview deployments).

---

## 6. Deploying the Frontend on Netlify

The repository includes a root [`netlify.toml`](netlify.toml) pre-configured with `base = "frontend"`, `command = "npm run build"`, `publish = "dist"`, Node 20, and SPA fallback redirects.

1. Push this repository to GitHub (or GitLab / Bitbucket).
2. Open the **Netlify Dashboard** -> **Add new site** -> **Import an existing project** -> select your repository.
3. Netlify automatically reads [`netlify.toml`](netlify.toml) (Base directory: `frontend`, Build command: `npm run build`, Publish directory: `frontend/dist`).
4. Under **Site configuration** -> **Environment variables**, add:
   - `VITE_API_BASE_URL` = `https://<your-deployed-backend-domain>` (no trailing slash).
5. Click **Deploy site**.
6. Add your Netlify URL (e.g. `https://iicm-validator.netlify.app`) to `CORS_ORIGINS` on your backend host (and optionally `CORS_ORIGIN_REGEX=^https://.*\.netlify\.app$` for Deploy Previews).

> Both **Vercel** and **Netlify** work from this exact same codebase without maintaining separate branches or builds.

---

## 7. Hosting the Backend & External Services (Without Docker)

Because the backend requires FFmpeg, LibreOffice, libmagic, up to 250 MB uploads, multi-minute processing, and persistent storage, host `backend/` on a native Python PaaS or Linux server:

### Recommended Option A: Railway (Native Nixpacks — Zero Docker)

This repo includes [`nixpacks.toml`](nixpacks.toml), which installs Python 3.12, `ffmpeg`, `libreoffice`, and `file` (libmagic) natively without Docker.

1. Create a **Railway** project and connect your GitHub repository.
2. Railway auto-detects `nixpacks.toml` and builds the backend natively.
3. Attach a **Railway Volume** mounted at `/data/storage` (for persistent uploads, processed files, thumbnails, reports, and organizer evidence).
4. Add a **PostgreSQL** database service in Railway (or use a free-tier **Neon** / **Supabase** PostgreSQL database).
5. Set backend environment variables in Railway:
   - `APP_ENV=production`
   - `DATABASE_URL=<your-postgres-connection-uri>`
   - `STORAGE_ROOT=/data/storage`
   - `TASK_QUEUE_MODE=local`
   - `LOCAL_WORKER_CONCURRENCY=2`
   - `CORS_ORIGINS=https://<your-vercel-or-netlify-domain>`
   - `CORS_ORIGIN_REGEX=^https://.*\.(vercel\.app|netlify\.app)$` (optional, for preview URLs)
   - `REVERSE_IMAGE_SEARCH_PROVIDER=copyseeker`
   - `COPYSEEKER_API_KEY=<your-copyseeker-key>`
6. Enable public networking (Generate Domain) on the backend service, verify `https://<backend-domain>/api/v1/health`, and copy that domain into `VITE_API_BASE_URL` on Vercel/Netlify.

### Option B: Linux VPS / Institutional TSG Server (Native systemd — Zero Docker)

1. Install prerequisites: `sudo apt-get install -y python3 python3-venv ffmpeg libreoffice-writer-nogui libmagic1` (and optionally PostgreSQL).
2. Clone the repo, run `make install-backend`, configure `.env` with `APP_ENV=production`, `DATABASE_URL`, `STORAGE_ROOT`, `CORS_ORIGINS`, and `COPYSEEKER_API_KEY`.
3. Run `./scripts/start-backend.sh` under `systemd` behind Nginx/Caddy with HTTPS (set `client_max_body_size 300M;` in Nginx for 250 MB uploads).

### Optional Scaling: External Redis + Dedicated RQ Worker

By default (`TASK_QUEUE_MODE=local`), background stages run in an in-process thread pool so no Redis server is needed. If you run multiple backend replicas or want durable job queues across restarts:

1. Provision a managed Redis instance (e.g. **Upstash Redis** free tier or **Railway Redis**).
2. Set `TASK_QUEUE_MODE=redis` and `REDIS_URL=rediss://...` on the backend.
3. Deploy a second service from the same repo running `cd backend && /opt/venv/bin/python -m app.workers.run_worker` with the **same** shared persistent storage mount and environment variables.

---

## 8. Known Limitations & Platform Constraints

- **Vercel / Netlify Serverless Limits**: Do **not** route `/api/*` uploads through Vercel or Netlify serverless proxy rewrites if submitting files larger than 4.5 MB (Vercel) / 6 MB (Netlify). Always point `VITE_API_BASE_URL` directly at your backend's HTTPS domain with CORS enabled.
- **Persistent Disk Required on Backend**: Stage 1 outputs are read by Stage 2, Stage 5, Compliance, thumbnail previews, and ZIP downloads. On PaaS hosts with ephemeral containers (e.g. Render Free / Railway without a volume), uploaded files will be lost on restart unless you attach a persistent volume to `STORAGE_ROOT`.
- **SQLite vs. PostgreSQL**: The default `sqlite:///./storage/validator.db` is great for local development and single-instance evaluation, but use managed **PostgreSQL** (`DATABASE_URL`) for production multi-user concurrency.
- **In-Process Worker (`TASK_QUEUE_MODE=local`)**: In-flight background jobs are interrupted if the backend process restarts mid-stage. Use `TASK_QUEUE_MODE=redis` with a separate RQ worker if you need crash-resilient job queuing across restarts.
- **LibreOffice & FFmpeg Memory**: Headless LibreOffice and FFmpeg video transcoding can spike RAM usage; allocate at least **1–2 GB RAM** on your backend host when processing large videos or documents.
- **Copyseeker API Costs & Rate Limits**: Stage 2 reverse-image search sends direct image uploads to Copyseeker (`REVERSE_IMAGE_SEARCH_RATE_LIMIT_RPS=1.0`, 20 MB per image max). Without `COPYSEEKER_API_KEY`, Stage 2 explicitly reports `provider_not_configured` and never fabricates matches.
- **Free-Tier Sleep / Cold Starts**: Some free-tier backend hosts spin down idle instances after 15 minutes, which can cause a brief delay on the first `/api/v1/health` poll or interrupt long background jobs if the instance sleeps.
