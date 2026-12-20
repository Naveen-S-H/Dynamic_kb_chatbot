# Architectural Decisions Log

Every major architectural decision is recorded here using the format:
**Question -> Options -> Decision -> Reason**.

---

## ADR-001: Backend Framework & Async Runtime

- **Question:** Which Python web framework should power the RAG & Knowledge Base API?
- **Options:**
  1. **FastAPI** (ASGI, native `async/await`, Pydantic v2 validation, OpenAPI schema generation)
  2. **Flask** (WSGI, synchronous by default, requires extensions for typing/OpenAPI)
  3. **Django + DRF** (batteries-included ORM/admin, heavier sync-first abstractions for NoSQL + vector DBs)
- **Decision:** FastAPI running on Uvicorn.
- **Reason:** Our workload is I/O-bound (concurrent calls to MongoDB, Qdrant, and Gemini LLM/embedding APIs, plus future SSE/WebSocket streaming). FastAPI gives native async support, strict request/response typing, and clean `Depends()` injection for testing.

---

## ADR-002: Dual-Database Split (MongoDB + Qdrant)

- **Question:** How should we store application state (sources, documents, ingestion jobs, chat history) alongside vector embeddings?
- **Options:**
  1. **MongoDB + Qdrant** (MongoDB for flexible document/metadata/chat records; Qdrant for high-dimensional vector search + payload filtering)
  2. **PostgreSQL + pgvector** (single relational database with vector extension)
  3. **MongoDB Atlas Vector Search only** (requires Atlas cloud or specific enterprise search setup)
- **Decision:** MongoDB (`motor` async driver) + Qdrant (`AsyncQdrantClient`).
- **Reason:** Separates transactional/hierarchical document metadata and chat transcripts from HNSW vector indexing. Qdrant supports fast payload-filtered ANN search (`is_active`, `document_id`, `source_id`) out of the box in a lightweight local Docker container, while MongoDB handles evolving ingestion schemas cleanly.

---

## ADR-003: Fail-Fast Typed Configuration (`pydantic-settings`)

- **Question:** How should environment variables be loaded and validated?
- **Options:**
  1. **`pydantic-settings` `BaseSettings`** with explicit required fields (no unsafe silent defaults for secrets/URLs)
  2. Raw `os.getenv(...)` calls scattered across modules
  3. YAML/JSON config files checked into the repo
- **Decision:** Centralized `Settings(BaseSettings)` in `backend/app/config.py` loaded via `get_settings()`.
- **Reason:** Misconfigured `GOOGLE_API_KEY`, `AUTH_SECRET_KEY`, `MONGO_URL`, or `QDRANT_URL` causes an immediate, descriptive `ValidationError` at startup rather than failing mid-request in production.

---

## ADR-004: Explicit Dependency Injection via `app.state` (No Global DB Singletons)

- **Question:** How should database clients be instantiated, shared across requests, and cleaned up?
- **Options:**
  1. **Lifespan-managed clients on `app.state`** exposed through FastAPI `Depends()` providers in `backend/app/deps.py`
  2. Module-level global `client = AsyncIOMotorClient(...)` imported anywhere
- **Decision:** Create and verify clients inside FastAPI's `lifespan`, store them on `app.state`, close both on shutdown, and read them via `deps.py`.
- **Reason:** Prevents import-time network side effects, guarantees clean shutdown of connection pools, binds clients to the active event loop (critical on Windows and in async pytest), and lets tests swap DB dependencies cleanly via `app.dependency_overrides`.

---

## ADR-005: Structured JSON Logging Without Import-Time Side Effects

- **Question:** How should application logs track requests across async boundaries and write to disk safely?
- **Options:**
  1. **Explicit `setup_logging()` called in `lifespan`**, using Python `logging` + JSON formatter + `RotatingFileHandler` + `ContextVar` for `request_id`
  2. Configuring handlers or deleting/truncating log files at module import time
  3. Plain unstructured `print()` or default text logs
- **Decision:** Explicit `setup_logging()` initialized during app startup, paired with `RequestIDMiddleware` binding a `ContextVar`.
- **Reason:** Avoiding import-time file I/O prevents `pytest` or CLI tools from accidentally creating or wiping log files just by importing `app`. `ContextVar` isolates `request_id` per async task so concurrent requests never interleave IDs.

---

## ADR-006: Static First-Party CORS Policy

- **Question:** How should CORS be configured initially for the upcoming Next.js frontend and eventual embeddable widget?
- **Options:**
  1. **Strict allowlist (`FIRST_PARTY_ORIGINS`) with `allow_credentials=True`** for first-party routes
  2. Wildcard `allow_origins=["*"]` with credentials
- **Decision:** Use static `FIRST_PARTY_ORIGINS` from `.env` in Phase 1.
- **Reason:** Browsers reject `allow_origins=["*"]` combined with `allow_credentials=True`, and wildcard CORS exposes authenticated admin/KB endpoints to arbitrary origins. When the embeddable third-party widget is added later, only public widget endpoints will use origin-validated public headers/tokens rather than loosening global CORS.

---

## ADR-007: Windows Runtime & BLAS Threading Guards

- **Question:** How do we prevent Windows event-loop quirks and CPU thread oversubscription in local development?
- **Options:**
  1. Set `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, and `WindowsProactorEventLoopPolicy()` at process entry (`main.py`)
  2. Rely on OS/library defaults
- **Decision:** Apply both guards explicitly at the top of `backend/app/main.py`.
- **Reason:** Prevents BLAS/OpenMP thread-pool contention when running numeric/vector libraries under multi-worker or async servers, and ensures consistent subprocess/socket behavior on Windows (`win32`).

---

## ADR-008: Health Check Semantics (`/health`)

- **Question:** What should `GET /health` check and return?
- **Options:**
  1. Active ping of both MongoDB (`ping` command) and Qdrant (`get_collections`), reporting per-service status + latency in ms, returning `200` if all healthy and `503` if any fails
  2. Static `200 {"status": "ok"}` without checking downstream dependencies
- **Decision:** Active dependency probe returning `200` (healthy) or `503` (degraded) with isolated per-dependency error reporting.
- **Reason:** Container orchestrators, load balancers, and developers need to know immediately if the API is up but a backing store is unreachable, and per-service latency makes local/prod debugging fast.

---

## ADR-009: Email + Password Auth First vs OAuth Providers

- **Question:** How should first-party users and admins authenticate in Stage 2?
- **Options:**
  1. **Email + Password** stored locally in MongoDB, designed so OAuth providers (e.g., Google OAuth) can be linked later via provider sub-IDs
  2. External OAuth/OIDC only (Google/GitHub) from day one
- **Decision:** Email + Password first, with clean user schema (`role`, `is_active`, unique `email`).
- **Reason:** Keeps Stage 2 self-contained and testable offline without third-party OAuth app credentials, while supporting local admin seeding via CLI. External OAuth can later attach to existing user records by verified email or an `oauth_accounts` subdocument.

---

## ADR-010: `HttpOnly` `SameSite=Lax` JWT Cookies vs `localStorage` Bearer Tokens

- **Question:** How should JWT session tokens be stored and transmitted by our first-party Next.js app (while keeping room for a future third-party embeddable widget)?
- **Options:**
  1. **`HttpOnly`, `SameSite=Lax` cookies** for the first-party Next.js app; separate **ephemeral Bearer site-key / origin-scoped tokens** later for the third-party widget
  2. Store JWTs in browser `localStorage` and send `Authorization: Bearer` everywhere
- **Decision:** `HttpOnly` + `SameSite=Lax` cookies (`Secure=True` in production HTTPS, `False` on local HTTP) for first-party routes.
- **Reason:** JavaScript (including XSS payloads) cannot read `HttpOnly` cookies, whereas `localStorage` is fully readable by any injected script. `SameSite=Lax` blocks cross-site POST CSRF attacks while allowing normal top-level navigation. Later, when an embeddable widget runs on third-party customer domains (where third-party cookies are blocked), widget endpoints will intentionally use short-lived Bearer site-key tokens scoped strictly to public chat.

---

## ADR-011: Argon2id (`pwdlib[argon2]`) vs `bcrypt` (`passlib`)

- **Question:** Which password hashing algorithm and library should protect user passwords?
- **Options:**
  1. **Argon2id via `pwdlib[argon2]`**
  2. `bcrypt` via `passlib[bcrypt]`
- **Decision:** Argon2id via `pwdlib[argon2]`.
- **Reason:** `bcrypt` silently truncates passwords at 72 bytes (which can surprise users with long passphrases unless pre-hashed) and `passlib` is unmaintained with Python 3.12+ compatibility warnings. Argon2id is the modern PHC/OWASP-recommended memory-hard hash with no 72-byte ceiling and built-in constant-time verification via `argon2-cffi`.

---

## ADR-012: `PyJWT` & Narrow Exception Boundaries vs Generic `except Exception`

- **Question:** Which JWT library and error-handling boundary should validate session cookies?
- **Options:**
  1. **`PyJWT`** (`jwt.encode` / `jwt.decode` with explicit `algorithms=[...]`) catching **only** `InvalidTokenError` around token parsing
  2. `python-jose` or wrapping the entire `get_current_user` dependency in `try ... except Exception`
- **Decision:** `PyJWT` with a dedicated `InvalidTokenError` caught *only* around `decode_access_token`.
- **Reason:** `PyJWT` is actively maintained and enforces explicit allowed algorithms (`algorithms=[settings.jwt_algorithm]`, preventing `alg=none` or key-confusion attacks). Isolating the `try/except` strictly to JWT decoding ensures MongoDB timeouts or `403 Forbidden` checks are never swallowed into `401 Unauthorized`.

---

## ADR-013: In-Memory Sliding-Window Rate Limiter Behind an Interface

- **Question:** How should we protect `POST /auth/login` against brute-force attempts without requiring Redis in Stage 2?
- **Options:**
  1. **Async in-memory sliding-window limiter** behind a clean `RateLimiter` protocol (`check(key) -> RateLimitResult`)
  2. Add a Redis container immediately just for login rate limiting
- **Decision:** In-memory sliding-window limiter using `time.monotonic()` and `asyncio.Lock`, abstracted behind `RateLimiter`.
- **Reason:** Avoids extra infrastructure complexity during single-process local development while enforcing `429 Too Many Requests` + `Retry-After` today. Because routes depend on the `RateLimiter` interface via `deps.py`, swapping to a Redis-backed implementation for multi-worker production is a drop-in change.

---

## ADR-014: Provider-Agnostic `LLMProvider` Adapter & `gemini-2.5-flash` Default

- **Question:** How should we integrate LLM generation without locking application business logic to one vendor SDK, and which default Gemini model should we target?
- **Options:**
  1. **Strategy/Adapter ABC (`LLMProvider`)** with normalized `ChatMessage` (`system`, `user`, `assistant`) and provider-specific adapters (`GeminiProvider` using `gemini-2.5-flash`, `GroqProvider` using `llama-3.3-70b-versatile`)
  2. Call `google-genai` directly inside API routes and services, or default to older `gemini-2.0-flash`
- **Decision:** Use `LLMProvider` ABC + `gemini-2.5-flash` as the primary default model, with `GroqProvider` as a secondary text adapter.
- **Reason:** `gemini-2.0-flash` is deprecated/superseded; `gemini-2.5-flash` offers better reasoning, lower latency-to-quality ratio, and active long-term support. Isolating vendor quirks (e.g., Gemini requiring `"model"` instead of `"assistant"`, separate `system_instruction`) inside each adapter prevents SDK leakage across RAG, chat, and testing layers.

---

## ADR-015: Single Locked Embedding Model & Dimension per Qdrant Collection

- **Question:** Should embedding requests be switchable dynamically across providers, or locked to one model/dimension per vector collection?
- **Options:**
  1. **Lock one embedding model (`gemini-embedding-001`) and dimension (`3072`)** per Qdrant collection and fail fast if a returned vector's length mismatches `settings.embedding_dim`
  2. Allow switching embedding providers/models freely against the same Qdrant collection
- **Decision:** Lock each Qdrant collection to a single embedding model and validate `len(vector) == settings.embedding_dim` on every `embed()` call.
- **Reason:** Vectors from different embedding models (or different dimensions) live in incompatible geometric spaces—mixing them silently corrupts Cosine similarity search or triggers Qdrant dimension errors. Failing fast in the embedding adapter catches misconfiguration before bad vectors ever reach Qdrant.

---

## ADR-016: Mandatory `FakeLLMProvider` for Automated Tests

- **Question:** How should `pytest` verify streaming, token usage, cost computation, and fallback logic?
- **Options:**
  1. **Deterministic `FakeLLMProvider(LLMProvider)`** implementing the exact same interface for all automated unit/integration tests, plus a separate manual CLI (`scripts/check_llm.py`) for live API smoke-checking
  2. Call live Gemini/Groq APIs inside `pytest`
- **Decision:** `FakeLLMProvider` is mandatory in `pytest`; CI/automated tests must never hit paid external LLM APIs.
- **Reason:** Live LLM calls are slow, non-deterministic, rate-limited, incur real cost, and fail offline or without secrets in CI. A deterministic fake provider makes streaming order, cost math, error retries, and RAG prompts 100% reproducible.

---

## ADR-017: Pre-Token-Only Provider Fallback Policy

- **Question:** When a primary LLM provider fails, when is it safe to fall back to a secondary provider?
- **Options:**
  1. **Fall back ONLY if the primary fails before yielding any text token**
  2. Fall back mid-stream after partial text has already been sent to the user
- **Decision:** Retry or fall back only *before* the first text delta is emitted; once text has started streaming, emit an explicit `StreamEvent(type="error", ...)` and stop.
- **Reason:** Switching models mid-response stitches two different completions together (different wording, tone, and context assumptions), corrupting the streamed answer and misleading the user.

---

## ADR-018: Configurable `USD_TO_INR_RATE` for Local Currency Cost Tracking

- **Question:** How should token usage costs be converted into Indian Rupees (`INR`)?
- **Options:**
  1. **Configurable `USD_TO_INR_RATE` setting in `.env`** (default `85.0`) storing both `cost_usd` and `cost_inr` on `TokenUsage` and `usage_logs`
  2. Call a live FX rate HTTP API during every LLM response
- **Decision:** Store both `cost_usd` (canonical vendor currency) and `cost_inr` (computed using `settings.usd_to_inr_rate`).
- **Reason:** Vendor billing is denominated in USD while reporting/dashboards need INR. Calling an external FX API on the hot chat path adds latency and failure risk, whereas keeping `cost_usd` as the source of truth alongside a configurable `USD_TO_INR_RATE` makes per-request math instant, deterministic, and easy to update.

---

## ADR-019: Static HTTP Extraction (`httpx` + `trafilatura` + `pypdf`) vs Playwright-First

- **Question:** How should the ingestion pipeline fetch and extract web pages and PDFs?
- **Options:**
  1. **Async `httpx` + `trafilatura` (HTML-to-Markdown) + `pypdf` (PDF text)** run off the event loop via `asyncio.to_thread`
  2. Launch a headless Chromium/Playwright browser for every crawled URL
- **Decision:** Use `httpx` + `trafilatura` + `pypdf` by default.
- **Reason:** Documentation sites, blogs, sitemaps, and PDFs are almost always static or SSR HTML. `httpx` + `trafilatura` takes milliseconds and megabytes of RAM (instead of hundreds of MB per browser tab), strips navbars/footers/boilerplate cleanly into Markdown, and can enforce strict SSRF DNS/redirect hooks at the socket/HTTP layer. Heavy JS-only SPAs can be added as an opt-in fallback later if needed.

---

## ADR-020: Deterministic Heading-Aware Chunking vs LLM-Per-Chunk Summaries

- **Question:** How should extracted Markdown documents be split for embedding?
- **Options:**
  1. **Deterministic heading-aware splitter** tracking `#`/`##`/`###` hierarchy (`heading_path`) with `CHUNK_MAX_CHARS` and `CHUNK_OVERLAP_CHARS`, prepending `heading_path` to each chunk
  2. Call an LLM to summarize or split every chunk during ingestion
- **Decision:** Deterministic heading-aware Markdown chunking.
- **Reason:** Zero LLM generation cost during ingestion, fast and reproducible chunk boundaries, and prepending `heading_path` (e.g., `"Pricing > Enterprise Plans"`) preserves hierarchical context when chunks are retrieved in isolation.

---

## ADR-021: SHA-256 `content_hash` Diff Sync + Upsert-Before-Delete Vector Replacement

- **Question:** How should re-syncs avoid wasted embedding costs and prevent search downtime while updating documents?
- **Options:**
  1. **Compute SHA-256 `content_hash` per document:** skip unchanged active documents; on change, generate deterministic UUIDv5 point IDs, **upsert new vectors first**, then delete stale `content_hash` points for that `document_id`
  2. Delete all points for a document/source first, then re-embed and insert
- **Decision:** Diff via `content_hash` and always upsert new vectors *before* deleting old ones.
- **Reason:** Skipping unchanged pages cuts embedding API cost to zero on routine re-syncs. If embedding or Qdrant upsert fails mid-way during an update, upsert-before-delete ensures the old chunks remain searchable instead of leaving a broken empty gap in the knowledge base.

---

## ADR-022: Single Qdrant Collection with Payload Filters (`is_active`, `document_id`, `source_id`)

- **Question:** Should each ingested source get its own Qdrant collection, or share one collection with indexed metadata filters?
- **Options:**
  1. **One shared Qdrant collection** (`knowledge_chunks`) with payload indexes on `is_active` (bool), `document_id` (keyword), and `source_id` (keyword)
  2. Create a separate Qdrant collection per knowledge source
- **Decision:** One shared collection with indexed payload filters.
- **Reason:** Qdrant HNSW indexes scale better in a single collection than managing dozens of tiny per-source collections, allows single-query top-K retrieval across the entire company KB, and supports instant soft-toggling (`is_active=false`) or cascade deletes by `source_id`/`document_id`.

---

## ADR-023: DNS-Resolved SSRF Guard + Redirect-Hook Enforcement

- **Question:** How should the crawler prevent Server-Side Request Forgery (SSRF) against internal services or cloud metadata endpoints?
- **Options:**
  1. **Pre-flight DNS resolution (`socket.getaddrinfo`) rejecting private/loopback/link-local/reserved/multicast/non-global IPs (including IPv4-mapped IPv6), PLUS an `httpx` request hook validating every redirect hop**
  2. String-matching only `"localhost"` and `"127.0.0.1"` in the input URL
- **Decision:** Full DNS resolution + IP classification on initial URLs *and* every redirect hop.
- **Reason:** String blocklists are trivially bypassed via `http://2130706433`, `http://[::ffff:127.0.0.1]`, DNS records pointing to `169.254.169.254`, or a public URL returning `302 Location: http://127.0.0.1:8001/admin/ping`. Validating resolved IPs on every hop blocks both initial and redirect-based SSRF.

---

## ADR-024: History-Conditional Conversational Query Rewriting

- **Question:** How should follow-up questions containing pronouns or ellipses (e.g., `"What about enterprise?"`) be embedded for vector search?
- **Options:**
  1. **Rewrite using `llm_provider` ONLY when conversation history exists; skip rewriting on Turn 1**
  2. Embed raw follow-up messages directly, or always call a rewriter LLM even on Turn 1
- **Decision:** Rewrite follow-ups conditionally when `recent_messages` is non-empty; bypass rewriting on Turn 1.
- **Reason:** Raw follow-ups lack key nouns and retrieve irrelevant chunks. Skipping the rewrite call on Turn 1 saves ~300–500 ms latency and LLM cost when the first message is already self-contained.

---

## ADR-025: Similarity Threshold Abstention (`0.45`) + Polite Fallback Message

- **Question:** What should happen when Qdrant returns no active chunks scoring at or above `SIMILARITY_THRESHOLD`?
- **Options:**
  1. **Abstain cleanly and stream `FALLBACK_MESSAGE`** instead of letting the LLM answer from general pretraining memory
  2. Always send top-K results to the LLM regardless of low similarity score
- **Decision:** Enforce `score >= similarity_threshold` (`0.45` default) and abstain with `FALLBACK_MESSAGE` when no evidence qualifies (unless another tool resolved the request).
- **Reason:** Prevents confident hallucinations on out-of-scope or undocumented topics and makes unsupported answers auditable via `abstained: true`.

---

## ADR-026: Structured JSON Tool-Calling Loop vs Regex Text Delimiters

- **Question:** How should the agentic loop select between `search_kb`, `capture_lead`, admin webhooks, and answering?
- **Options:**
  1. **Structured JSON decision schema (`{"action": "tool", "tool_name": ..., "arguments": {...}}` / `{"action": "answer"}`)** bounded by `MAX_TOOL_ITERATIONS=3`
  2. Parse ad-hoc text tags like `[CALL:search_kb(...)]` via regex
- **Decision:** Structured JSON tool-calling parsed strictly via `json.loads` / Pydantic validation, capped at `MAX_TOOL_ITERATIONS`.
- **Reason:** Regex delimiter parsing breaks easily on nested quotes, markdown code blocks, and partial JSON. A bounded structured loop works uniformly across `GeminiProvider`, `GroqProvider`, and `FakeLLMProvider`, and prevents infinite tool loops.

---

## ADR-027: NDJSON Streaming & Cookie-Decoupled Chat Pipeline

- **Question:** How should chat responses stream to clients and stay reusable for both our Next.js app and a future embeddable widget?
- **Options:**
  1. **Pure async generator `stream_chat_reply(...)` decoupled from HTTP cookies/auth**, exposed over `application/x-ndjson` with `X-Accel-Buffering: no` and `Cache-Control: no-cache`
  2. Couple `request.cookies` and `Response` directly inside the RAG pipeline
- **Decision:** Keep `core/chat/pipeline.py` purely domain-typed (`user_id`, `conversation_id`, `user_message`, `db`, `qdrant`, `llm`, `embedder`, `settings`) and stream NDJSON (`metadata` → `content` → `end`).
- **Reason:** Decoupling HTTP auth from the pipeline lets First-Party Next.js routes (`get_current_user`) and future Public Widget routes (site-key/session token) share one battle-tested RAG engine. `X-Accel-Buffering: no` prevents Nginx/reverse proxies from buffering chunks until stream completion.

---

## ADR-028: SSRF-Guarded Admin Webhooks with Dot-Notation Projection

- **Question:** How can admins attach custom REST webhooks as chatbot tools safely without risking SSRF or context bloat?
- **Options:**
  1. **Validate webhook URLs with `validate_url_async` at creation time AND on every execution/redirect hop**, cast parameters safely, and project responses using dot-notation `response_paths`
  2. Allow arbitrary `httpx` requests and inject raw JSON bodies into the LLM prompt
- **Decision:** Mandatory SSRF guard + redirect hook on every webhook call, plus dot-notation response filtering.
- **Reason:** Webhooks are user-triggered outbound HTTP calls from our server—without SSRF checks, a misconfigured or compromised admin webhook could probe internal metadata/DB endpoints. Dot-notation projection strips noisy fields so only relevant attributes consume prompt tokens.

---

## ADR-029: Buffered NDJSON Stream Parser & `AbortController` Cancellation

- **Question:** How should the Next.js frontend consume `POST /chat/send` NDJSON streams reliably and support stopping mid-generation?
- **Options:**
  1. **Fetch `ReadableStream` + `TextDecoder({ stream: true })` with a cross-chunk line buffer and `AbortController` signal**
  2. Call `JSON.parse()` directly on each raw TCP chunk or wait for the full response text
- **Decision:** Maintain a persistent string `buffer` across `reader.read()` iterations, splitting on `\n` and retaining incomplete trailing bytes until the next chunk arrives (plus flushing any final line when `done` is true), paired with an `AbortController` per active stream.
- **Reason:** HTTP/TCP chunks split arbitrarily across byte boundaries (including multi-byte UTF-8 characters and mid-JSON lines). `TextDecoder({ stream: true })` preserves split UTF-8 sequences and line buffering prevents spurious `SyntaxError` failures. `AbortController` cancels the underlying HTTP connection immediately when the user clicks **Stop Generating** or starts a new message.

---

## ADR-030: `credentials: "include"` & Consistent `localhost` Origin Alignment

- **Question:** How should the Next.js app (`http://localhost:3000`) exchange `HttpOnly` JWT cookies with the FastAPI backend (`http://localhost:8001`)?
- **Options:**
  1. **Attach `credentials: "include"` on all `fetch` calls and keep both apps strictly on `localhost` (`localhost:3000` -> `localhost:8001`)** matching `FIRST_PARTY_ORIGINS`
  2. Mix `127.0.0.1` and `localhost` or fall back to storing JWTs in `localStorage`
- **Decision:** Use `credentials: "include"` with matching `localhost` hostnames on both frontend and backend.
- **Reason:** Browsers treat `localhost` and `127.0.0.1` as distinct hosts/origins for CORS and cookie storage, and cross-port `fetch` omits cookies unless `credentials: "include"` is explicitly set.

---

## ADR-031: Shared `AdminLayout` Route Guard (UX Convenience vs Backend Enforcement)

- **Question:** How should `/admin/*` pages guard admin-only UI views in Next.js?
- **Options:**
  1. **Shared `AdminLayout` (`src/app/admin/layout.tsx`) verifying `GET /auth/me` (`role === "admin"`)** with loading spinner and redirect on unauthorized access
  2. Duplicate auth checks in every admin subpage or rely on client-side checks alone
- **Decision:** Centralize the UX guard in `AdminLayout` while keeping `require_admin` enforcement on every `/admin/*` FastAPI route.
- **Reason:** Client-side React guards only improve UX (preventing flash of admin UI or redirecting unauthenticated users); real authorization must always live on the FastAPI backend (`require_admin`), because anyone can inspect or modify browser JS.

---

## ADR-032: Quantitative RAG Evaluation Harness (`questions.jsonl` + `run_eval.py`)

- **Question:** How should we tune parameters like `SIMILARITY_THRESHOLD`, `RAG_TOP_K`, and `CHUNK_MAX_CHARS` safely without breaking existing queries?
- **Options:**
  1. **Versioned JSONL evaluation set (`direct`, `followup`, `unanswerable`) measuring Recall@K, Citation Accuracy, Keyword Grounding, Abstention Accuracy, P50/P95 latency, and USD/INR cost**
  2. Manually spot-check a couple of questions in Swagger/UI after changing thresholds
- **Decision:** Maintain `backend/eval/questions.jsonl` and `backend/eval/run_eval.py`, logging baseline and tuned runs in `docs/eval_results.md`.
- **Reason:** Manual spot-checks suffer from tunnel vision—raising `SIMILARITY_THRESHOLD` to fix one false positive often silently breaks recall on valid follow-ups. Measuring both answerable recall and unanswerable abstention together exposes precision/recall trade-offs objectively.

---

## ADR-033: Two Evaluation Modes (`retrieval` vs `full`)

- **Question:** Should every evaluation run invoke the full generative LLM pipeline?
- **Options:**
  1. **Support `--mode retrieval` (embeddings + Qdrant only) AND `--mode full` (end-to-end `stream_chat_reply`)**
  2. Only support full end-to-end LLM evaluation
- **Decision:** Provide both `retrieval` and `full` modes.
- **Reason:** `retrieval` mode runs in seconds for pennies, isolating chunking, query rewriting, and `SIMILARITY_THRESHOLD` bugs before spending generation tokens in `full` mode.

---

## ADR-034: Offline-Safe GitHub Actions CI vs Live API CI

- **Question:** What should run automatically on every `push` and `pull_request` in GitHub Actions?
- **Options:**
  1. **Run offline `pytest` (using `FakeLLMProvider` + in-memory DB fakes) and `frontend` ESLint + `next build` in CI**; keep live Gemini/Qdrant evaluation as a manual local CLI (`python -m eval.run_eval`)
  2. Put live `GOOGLE_API_KEY` calls into CI tests
- **Decision:** CI stays 100% offline with zero paid API keys.
- **Reason:** Keeps CI fast, deterministic, fork-safe (no secret leakage on PRs), and free of upstream rate-limit flakiness.
