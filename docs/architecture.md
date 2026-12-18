# System Architecture (Phase 0 & Phase 1)

## High-Level Overview

This project is an AI Chatbot backed by a **Dynamic Knowledge Base**. The backend is designed around strict separation of concerns so that:
1. A **Next.js first-party app** can manage knowledge sources, inspect ingestion status, and chat with citations.
2. An **embeddable widget** can later consume isolated public chat endpoints without compromising admin/KB security boundaries.

```text
+-------------------+         HTTP / JSON          +----------------------------------+
|   Next.js App     |  ------------------------->  |        FastAPI Backend           |
| (localhost:3000)  |  <-------------------------  |                                  |
+-------------------+    X-Request-ID + CORS       |  RequestIDMiddleware             |
                                                   |  CORSMiddleware (1st-party)      |
                                                   |  Depends(get_db / get_qdrant)    |
                                                   +----------------+-----------------+
                                                                    |
                                            +-----------------------+-----------------------+
                                            |                                               |
                                            v                                               v
                              +---------------------------+                   +---------------------------+
                              |         MongoDB           |                   |          Qdrant           |
                              |  - Knowledge Sources      |                   |  - Dense Vectors (3072d)  |
                              |  - Documents & Versions   |                   |  - Cosine Similarity      |
                              |  - Ingestion Jobs         |                   |  - Payload Indexes:       |
                              |  - Chat Sessions/Messages |                   |    is_active,             |
                              +---------------------------+                   |    document_id, source_id |
                                                                              +---------------------------+
```

## Module Responsibilities (`backend/app/`)

| Module | Responsibility |
| --- | --- |
| `config.py` | Loads and validates environment variables via `pydantic-settings`. Fails fast on startup if required secrets or connection strings are missing. |
| `core/logging.py` | Configures structured JSON logging (console + rotating file handler) and exposes a `ContextVar` for `request_id` correlation across async calls. |
| `db/mongo.py` | Defines `ensure_mongo_indexes(db)` to keep MongoDB collections and query indexes idempotent across restarts. |
| `db/qdrant.py` | Defines `ensure_qdrant_collection(qdrant, settings)` to idempotently create the Cosine vector collection (`embedding_dim=3072`) and payload indexes (`is_active`, `document_id`, `source_id`). |
| `deps.py` | FastAPI dependency providers (`get_db`, `get_qdrant`, `get_app_settings`) that read from `request.app.state` rather than global singletons. |
| `main.py` | Applies runtime guards, initializes logging and database clients inside `lifespan`, registers middleware, and exposes `GET /health`. |

## Request Lifecycle (Phase 1)

1. Incoming HTTP request hits `CORSMiddleware` (outermost for preflight handling) and `RequestIDMiddleware`.
2. `RequestIDMiddleware` reads `X-Request-ID` (or generates a UUIDv4), stores it in `request_id_ctx`, and attaches `X-Request-ID` to the HTTP response.
3. Route handlers request dependencies (`db`, `qdrant`) via `Depends(...)`, which pull the lifespan-managed clients from `request.app.state`.
4. Any log emitted during the request automatically includes the active `request_id` in its JSON payload.
