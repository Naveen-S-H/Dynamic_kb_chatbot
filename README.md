# Dynamic Knowledge Base AI Chatbot

A FastAPI and Next.js web application for ingesting custom documents, asking questions in real time, and managing an AI knowledge base.

- **Manage User Accounts:** Handle registration, login, and logout with Argon2id password hashing, `HttpOnly` JWT cookies, and role-based access control.
- **Ingest Knowledge Sources:** Crawl websites, parse sitemaps, upload PDFs, or paste plain text with SSRF protection, heading-aware chunking, and diff-based re-sync.
- **Chat with Real-Time Citations:** Stream grounded answers over NDJSON with follow-up query rewriting, clickable source citations, and polite refusal when evidence is missing.
- **Run Tools & Capture Leads:** Support structured lead collection and admin-configured REST webhooks during conversations, with usage and USD/INR cost tracking.
- **Operate Admin Console:** Manage sources, inspect or edit Qdrant vector chunks, tune retrieval thresholds, and monitor analytics and RAG evaluation results.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white)
![MongoDB](https://img.shields.io/badge/MongoDB-7-47A248?logo=mongodb&logoColor=white)
![Qdrant](https://img.shields.io/badge/Qdrant-Vector_DB-DC244C)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

## Tech Stack

- **Backend:** FastAPI, Motor (MongoDB), Qdrant Client, `google-genai`, `groq`, `trafilatura`, `pypdf`
- **Frontend:** Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS
- **Databases:** MongoDB 7, Qdrant

## Setup & Installation

**Prerequisites:** Python 3.11+, Node.js 20+, Docker Desktop, and a `GOOGLE_API_KEY`.

1. **Configure environment files:**
   ```powershell
   Copy-Item .env.example .env
   Copy-Item frontend\.env.example frontend\.env.local
   ```
   Update `GOOGLE_API_KEY`, `AUTH_SECRET_KEY`, and `QDRANT_API_KEY` in `.env`.

2. **Start MongoDB & Qdrant:**
   ```powershell
   docker compose up -d
   ```

3. **Install backend & seed an admin user:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
   cd backend
   ..\.venv\Scripts\python.exe -m scripts.create_admin --email admin@example.com --password "YourStrongPassword123"
   cd ..
   ```

4. **Install frontend dependencies:**
   ```powershell
   npm --prefix frontend install
   ```

> [!NOTE]
> Use `http://localhost:3000` in your browser and `http://localhost:8001` in `frontend/.env.local` (avoid mixing `localhost` and `127.0.0.1` so `HttpOnly` cookies work). Qdrant runs on port `6335`.

## Usage

Run backend and frontend in two terminals from the project root:

```powershell
# Terminal 1: FastAPI backend (http://localhost:8001)
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host localhost --port 8001 --reload

# Terminal 2: Next.js frontend (http://localhost:3000)
npm --prefix frontend run dev
```

- **App:** `http://localhost:3000`
- **API Docs:** `http://localhost:8001/docs`
- **Qdrant Dashboard:** `http://localhost:6335/dashboard`

## Testing & Evaluation

```powershell
# Backend offline tests (48 tests)
.\.venv\Scripts\python.exe -m pytest -c backend\pytest.ini backend\tests -v

# Frontend lint & build
npm --prefix frontend run lint
npm --prefix frontend run build

# Live RAG evaluation (from backend/)
..\.venv\Scripts\python.exe -m eval.run_eval --mode full --threshold 0.60
```

## Project Structure

```text
.
├── .github/workflows/ci.yml   # GitHub Actions CI
├── backend/
│   ├── app/                   # FastAPI routes, RAG pipeline, ingestion, LLM & DB layers
│   ├── eval/                  # Evaluation dataset & runner
│   ├── scripts/               # Admin seed & LLM check CLIs
│   └── tests/                 # Offline pytest suite
├── frontend/                  # Next.js App Router UI (/chat, /login, /register, /admin/*)
├── docs/                      # architecture.md, decisions.md, eval_results.md
├── docker-compose.yml         # MongoDB + Qdrant
└── LICENSE
```

## License

MIT License — see [LICENSE](LICENSE).
