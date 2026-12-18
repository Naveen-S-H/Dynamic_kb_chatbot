# Dynamic Knowledge Base AI Chatbot

A clean-room AI Chatbot with a Dynamic Knowledge Base built with **FastAPI**, **MongoDB**, **Qdrant**, and (upcoming) **Next.js** + an embeddable widget.

## Project Structure

```text
.
├── backend/
│   ├── app/
│   │   ├── api/         # HTTP route handlers (versioned / feature routers)
│   │   ├── core/        # Cross-cutting infrastructure (logging, middleware, security)
│   │   ├── db/          # Database setup, indexes, and collection bootstrap
│   │   ├── config.py    # Fail-fast typed settings via pydantic-settings
│   │   ├── deps.py      # FastAPI Depends() providers reading app.state
│   │   └── main.py      # App factory, lifespan, middleware, and /health
│   ├── tests/           # Pytest suite (unit + integration with overrides)
│   └── requirements.txt
├── docs/
│   ├── architecture.md  # System design & component boundaries
│   └── decisions.md     # Architecture Decision Records (ADRs)
├── docker-compose.yml   # Local MongoDB + Qdrant services
├── .env.example         # Template for required environment variables
└── .gitignore
```

## Quickstart (Phase 0 & Phase 1)

1. Copy `.env.example` to `.env` and fill in `GOOGLE_API_KEY`, `AUTH_SECRET_KEY`, and `QDRANT_API_KEY`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Start MongoDB and Qdrant:
   ```powershell
   docker compose up -d
   ```
3. Create a Python virtual environment and install backend dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r backend\requirements.txt
   ```
4. Run tests:
   ```powershell
   pytest backend\tests
   ```
5. Start the API server (from `backend/`):
   ```powershell
   uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8001 --reload
   ```
6. Verify health:
   `GET http://127.0.0.1:8001/health`
