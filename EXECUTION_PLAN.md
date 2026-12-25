# TechPulse: Architecture Review and Execution Plan

Status: implemented and deployed (phases 1 to 6). Date: 2026-12-22; deployment status updated 2026-12-25.
Scope: turn TechPulse from a half-built multi-tenant SaaS into a single-user, self-hosted personal application with a configuration UI.

This document is the roadmap. Each phase ends with acceptance criteria that must hold before the next phase starts. Section numbers follow the deliverables list of the review brief.

### Implementation status

| Phase | State | Evidence |
|---|---|---|
| 1 to 2 | Done | This document |
| 3 Backend | Done | `src/techpulse/`; no Supabase, Redis or LangChain imports remain |
| 4 UI | Done | `src/techpulse/web/`; checked in headless Chrome: sign-in, every page, validation errors, save, secret masking (the API never returns secret values), feed add, Run now, run details, dark mode |
| 5 Testing | Done | 158 tests (unit and integration against Postgres 16 with pgvector 0.6.2); ruff clean; old packages removed, along with Supabase, Redis, LangChain, LangGraph, Groq SDK, keyring, PyJWT, pandas and tenacity |
| 6 Deployment | Done and running in production | Dockerfile, compose, `deploy.sh` (including the one-time legacy import), backup and restore scripts, CI with a pgvector service, docs. The CD pipeline built the image and deployed it; `app` and `worker` pass their health checks. The legacy import first failed because the Supabase direct host is IPv6-only and Docker networks have no IPv6; it succeeded through the Supabase Session pooler (73 feeds, 904 articles, 2,300 feedback signals). The first test restore on the production host failed: dropping the `techpulse` schema also dropped the pgvector extension installed inside it, which a schema-only dump does not contain, so production was down for a few minutes until the dump was restored by hand. `restore.sh` now recreates the schema and extension first; the fixed script restored the same dump into a scratch database on the host with matching row counts. |

User-facing documentation: [README](README.md), [architecture](docs/architecture.md), [configuration](docs/configuration.md), [operations](docs/operations.md).

---

## 1. Project overview and actual scope

TechPulse reads RSS and Atom feeds, removes duplicate and stale stories, scores each story against the owner's interests with embeddings and an LLM, writes a short summary with a "why it matters" line, and sends a themed digest to Slack and/or Discord. Links in the digest record clicks and like/dislike/save feedback, which feeds back into ranking.

What the code actually does today, independent of what the docs claim:

| Capability | Where | State |
|---|---|---|
| Feed collection with browser headers, HTTP/2 and TLS fallback, per-domain throttle | `services/collector` | Works |
| URL and title de-duplication | Redis keys with a 7-day TTL | Works, but forgets after 7 days |
| Local embeddings (all-mpnet-base-v2, 768 dims) | `services/enricher/embedder.py` | Works |
| Semantic near-duplicate check, novelty, event clustering | pgvector RPCs in Supabase | Works; clustering output is never used |
| Heuristic pre-gate, LLM research agent, fact check, final score | `cli/pipeline.py`, `agents/research_agent.py` | Works, with a scoring bug (section 4) |
| Optional web context from Tavily | research agent | Works when enabled |
| Digest composition with LLM intro and keyword themes | `agents/composer_agent.py` | Works |
| Slack Block Kit and Discord chunked delivery, mark only accepted articles | `services/delivery` | Works, well tested |
| Signed click and feedback links, redirect validation, rate limit | `api/routes/articles.py` | Works |
| Feedback loop into source quality and interest centroids | three overlapping mechanisms | Partly redundant |
| Cited semantic search ("RAG") over saved articles | `api/routes/search.py` | Works, requires a Supabase user token |
| Weekly Hugging Face dataset export | `ranker/hf_exporter.py` | Works |
| Weekly retention purge | `shared/maintenance.py` | Works |
| Healthchecks.io job reporting | `scripts/cron_ping.py` | Works |
| Legacy "summarizer" and "deliver" services | `services/summarizer`, `pulse run summarize/deliver` | Dead parallel path |

The real scope is one person's news pipeline on one small ARM VM. There is exactly one consumer of every digest.

---

## 2. Existing architecture analysis

```mermaid
flowchart LR
  subgraph VM["OCI A1 VM (Docker Compose)"]
    API["api container<br/>FastAPI :8089"]
    SCHED["scheduler container<br/>supercronic + crontab"]
    REDIS[("redis container<br/>stream, dedup keys, caches")]
  end
  subgraph Cloud["Hosted services"]
    SB[("Supabase<br/>Postgres + pgvector<br/>Auth + PostgREST + RLS")]
    LLM["NVIDIA API (primary)<br/>Groq (fallback)"]
    TAV["Tavily (optional)"]
    HF["Hugging Face Hub"]
    HC["Healthchecks.io"]
  end
  CLI["pulse CLI<br/>(Supabase login, keyring)"]
  CF["Cloudflare Tunnel"] --> API
  SCHED -->|pulse run ...| REDIS
  SCHED --> SB
  SCHED --> LLM
  SCHED --> TAV
  SCHED --> HF
  SCHED --> HC
  API --> SB
  API --> REDIS
  CLI --> SB
  SCHED -->|webhooks| CHAT["Slack / Discord"]
```

### Components

| Component | Technology | Notes |
|---|---|---|
| Data store | Supabase Postgres via `supabase-py` (PostgREST) | 11 tables, 12 RPC functions, row-level security on every table |
| Auth | Supabase Auth (email/password, JWTs) | Used by the CLI login and by every API route |
| Queue | Redis stream `stream:raw` with a consumer group and a dead-letter stream | Between collect (3 h) and enrich (6 h) |
| Caches | Redis: URL/title seen keys, embedding cache, RAG cache, rate-limit counters, retry counters | |
| LLM access | LangChain + LangGraph + `langchain-groq` + `langchain-openai` + `groq` | Linear graphs only; no branching |
| Embeddings | sentence-transformers on CPU PyTorch | About 1 GB of the image |
| Scheduling | supercronic with a static crontab | Schedule changes need a rebuild |
| API | FastAPI with CORS for a planned Next.js dashboard that does not exist | |
| CLI | Typer + Rich, logs in to Supabase, stores tokens in the OS keyring | |
| Config | `.env` read by pydantic-settings; topics in `app_config`; webhooks in `tenant_profiles` | Three places, no UI |

### Dependency weight

Runtime dependencies that exist only for multi-tenancy, hosted services or framework layering: `supabase`, `upstash-redis`, `redis`, `langchain`, `langchain-core`, `langchain-groq`, `langchain-openai`, `langgraph`, `groq`, `keyring`, `pyjwt`, `pandas`, `psycopg2-binary`.

---

## 3. Current end-to-end execution flow

```mermaid
sequenceDiagram
  autonumber
  participant Cron as supercronic
  participant Col as collector
  participant R as Redis
  participant Pipe as pulse run all
  participant SB as Supabase
  participant LLM as NVIDIA/Groq
  participant Chat as Slack/Discord

  Cron->>Col: every 3 h: pulse run collect
  Col->>SB: SELECT active rss_sources (all tenants)
  Col->>Col: fetch feeds (async, throttled)
  Col->>R: check seen:{user}:{md5}, title:{user}:{slug}
  Col->>SB: app_config topics per user (blocked keywords)
  Col->>R: XADD stream:raw, SETEX seen keys
  Col->>SB: RPC increment_source_ingestion (per article)
  Cron->>Pipe: every 6 h: pulse run all
  Pipe->>Col: collect again
  Pipe->>R: XREADGROUP up to 50 messages
  loop each article (max_concurrency)
    Pipe->>Pipe: clean HTML, PII scrub, triage
    Pipe->>Pipe: embed (local model, Redis cache)
    Pipe->>SB: RPC is_near_duplicate, match_articles_recency, match_events_by_centroid
    Pipe->>SB: source quality, user centroids
    Pipe->>Pipe: heuristic score gate (base relevance fixed at 4.0)
    Pipe->>SB: RPC match_articles (history)
    Pipe->>LLM: research summary, then fact check
    Pipe->>SB: upsert article, compliance metadata, inference logs
    Pipe->>R: XACK
  end
  loop each tenant
    Pipe->>SB: undelivered articles, seniority boost
    Pipe->>LLM: digest intro
    Pipe->>Chat: Slack blocks / Discord chunks
    Pipe->>SB: mark delivered, RPC increment_source_delivery
  end
  Pipe->>Cron: exit code
  Cron->>Cron: cron_ping.py reports exit code to Healthchecks.io
```

Startup: the API container starts uvicorn and imports `shared.db`, which creates the Supabase client at import time and fails hard without `SUPABASE_URL` and `SUPABASE_KEY`. `scripts/deploy.sh` runs `scripts/migrate.py`, which applies the master schema over a direct Postgres connection and exits 0 even when it cannot connect.

Shutdown: supercronic gets 120 s to finish. An interrupted enrichment leaves messages pending in the consumer group; they are re-read on the next run, and a retry counter in Redis moves a message to the dead-letter stream after 3 failures.

---

## 4. Identified architectural problems and their impact

Severity: High means wrong results or data loss; Medium means reliability, security or cost; Low means maintainability.

| # | Problem | Evidence | Impact | Severity |
|---|---|---|---|---|
| P1 | The research agent never returns the LLM's relevance score | `ResearchState` has no `score`; `_research_and_persist_article` falls back to `4.0` | Ranking ignores the LLM's judgement; every article gets the same base relevance | High |
| P2 | Rejections are logged to `pipeline_audit_logs`, a table the schema never creates | `shared/db.log_rejection` | Every rejection reason is silently lost; tuning thresholds is guesswork | High |
| P3 | URL and title de-duplication expire after 7 days | Redis `SETEX` with `DEDUP_TTL` | Items still in a feed after 7 days can be processed and sent again | Medium |
| P4 | Composer failure drops the whole digest | `compose_digest` returns `{"empty": True, "error": ...}` if the intro LLM call fails | An LLM outage blocks delivery of already-scored articles | Medium |
| P5 | Three mechanisms update source quality, with different formulas | `increment_source_delivery`, `increment_source_click`, `feedback_processor` | Scores drift depending on which job ran last | Medium |
| P6 | Event clusters are computed and stored but never read | `clusterer.find_or_create_event`, `article_events` | Two extra round trips and an HNSW index per article for no output | Low |
| P7 | PII scrubbing runs on public news text | `compliance.scrub_pii` on every article and digest field | Security articles lose IP addresses and key examples; no personal data is protected | Medium |
| P8 | Configuration is split across `.env`, `app_config`, `tenant_profiles` and a crontab | | No single view; schedule changes need a rebuild; no validation | High for usability |
| P9 | The API requires Supabase user tokens and the CLI requires a Supabase login | `api/deps.py`, `cli/auth.py` | A single owner must run an identity provider to use their own tool | Medium |
| P10 | Duplicate pipelines | legacy `summarizer` and `deliver` commands next to `run all` | Two code paths with different scoring and delivery rules | Low |
| P11 | Supabase client created at import time | `shared/db.py` | Any import fails without hosted credentials; tests need dummy env vars | Low |
| P12 | Migrations "succeed" when the database is unreachable | `scripts/migrate.py` exits 0 | Deploys proceed against an old schema | Medium |
| P13 | Cost logging uses pricing for models that are not in use | `calculate_groq_cost` | Misleading numbers | Low |
| P14 | Redis is a second stateful service for a queue of at most a few hundred items | `compose.yaml` | Extra container, AOF file, eviction edge cases (`fields_list is None` handling) | Low |
| P15 | LangChain and LangGraph wrap two linear call chains | `research_agent.py`, `rag_agent.py` | Large dependency tree, version churn, harder error handling | Low |
| P16 | Breaking-news threshold is computed and never used | `digest["breaking"]` | Dead setting | Low |
| P17 | Coding standard forbids emojis in payloads, delivery uses them | `docs/coding_standards.md` vs `delivery/main.py` | Inconsistency | Low |

What is already good and must be kept: the delivery code that marks only accepted articles and keeps every Discord message under the limit, the signed click links with open-redirect checks, the per-domain throttle, the Healthchecks reporting, the non-root container, and the CPU-only PyTorch build.

---

## 5. Multi-user to single-user migration strategy

### What goes away

| Multi-user construct | Replacement |
|---|---|
| `tenant_profiles`, roles, quotas, `get_my_role`, `can_add_rss_source` | Nothing. Display name and webhooks become settings. |
| `user_id` on every table, every query and every Redis key | Removed |
| Row-level security policies | Removed. The database is private to the app; access control lives at the API edge. |
| Supabase Auth, CLI login, keyring token storage | One admin password for the web UI, an optional API token for scripts, direct database access for the CLI |
| Per-tenant delivery loop | One digest |
| `data_compliance_metadata`, `bias_safety_reports`, DLP scrubbing | Removed (P7). Secrets that belong to the owner are encrypted at rest instead. |

### What stays as a security boundary

- The web UI and `/api` require a session cookie from the admin password or a bearer API token.
- Public endpoints are limited to `/health` and the HMAC-signed click and feedback links.
- Secrets stored in the database (API keys, webhook URLs, tokens) are encrypted with a key that exists only in the environment.
- The database has no published port.

### Data migration

Existing data lives in Supabase under one `user_id`. The new schema lives in its own Postgres schema, `techpulse`, so it can sit in the same database as the old tables without name clashes. A one-shot, idempotent command copies the owner's data:

```
pulse import-legacy --from "$LEGACY_DATABASE_URL" [--user-id <uuid>]
```

It copies feeds, topic filters, display name, webhooks (decrypting `Encrypted:` values inside the legacy database with the old `ENCRYPTION_KEY`), articles with embeddings and delivery state, and feedback. Article IDs are preserved, so click and feedback links already posted in Slack and Discord keep working. The old database is only read.

```mermaid
flowchart LR
  OLD[("Supabase public schema<br/>multi-tenant")] -->|read only, filtered by user_id| IMP["pulse import-legacy"]
  IMP --> NEW[("Postgres schema techpulse<br/>single user")]
  IMP -->|decrypt in legacy DB| OLD
```

---

## 6. Proposed target architecture

```mermaid
flowchart LR
  subgraph VM["VM (Docker Compose)"]
    APP["app<br/>FastAPI + static UI<br/>:8089 on 127.0.0.1"]
    WRK["worker<br/>scheduler + job runner"]
    DB[("db<br/>Postgres 17 + pgvector<br/>schema techpulse")]
  end
  CF["Cloudflare Tunnel"] --> APP
  You["Owner (browser)"] --> CF
  APP --> DB
  WRK --> DB
  WRK --> LLM["OpenAI-compatible LLMs<br/>primary + fallback"]
  WRK --> TAV["Tavily (optional)"]
  WRK --> HF["Hugging Face (optional)"]
  WRK --> HC["Healthchecks.io (optional)"]
  WRK --> CHAT["Slack / Discord"]
  APP --> LLM
  CLI["pulse CLI"] --> DB
```

Two application processes share one image and one database. The database is the only stateful service and also serves as the job queue.

### Module layout

```
src/techpulse/
  config.py          bootstrap settings from the environment (DB URL, secret key, admin password)
  logging.py         loguru setup, text or JSON
  db.py              psycopg 3 connection pool, migrations runner, advisory job lock
  security.py        secret encryption, link signing, password check, session tokens
  settings/          settings schema (groups, fields, validation) and the store
  llm.py             OpenAI-compatible chat client with retry and provider fallback
  embeddings.py      local sentence-transformers model, lazy and thread-safe
  feeds.py           feed fetching, parsing, URL normalisation
  pipeline/          collect, enrich (scoring + research), compose, deliver, export, purge
  jobs.py            job registry, run recording, worker loop, Healthchecks pings
  integrations.py    "Test connection" checks for every integration
  legacy_import.py   one-shot import from the old Supabase schema
  web/               FastAPI app, auth, JSON API, public link endpoints, static UI
  cli.py             pulse command
migrations/          numbered SQL files applied in order
```

### Target pipeline

```mermaid
flowchart TD
  A["collect<br/>fetch feeds with ETag/Last-Modified"] --> B{"URL or title<br/>already known?"}
  B -- yes --> X1["skip"]
  B -- no --> C{"blocked keyword?"}
  C -- yes --> R1["insert status=rejected<br/>reason=blocked"]
  C -- no --> Q["insert status=queued"]
  Q --> E["enrich batch"]
  E --> F{"content long enough?"}
  F -- no --> R2["rejected: too_short"]
  F -- yes --> G["embed"]
  G --> H{"near duplicate?"}
  H -- yes --> R3["rejected: duplicate"]
  H -- no --> I["novelty, source quality,<br/>interest similarity"]
  I --> J{"heuristic score >= threshold?"}
  J -- no --> R4["rejected: heuristic"]
  J -- yes --> K["research: history + optional web<br/>LLM summary and relevance score<br/>optional fact check"]
  K --> L{"final score >= threshold?"}
  L -- no --> R5["rejected: score"]
  L -- yes --> M["status=ready"]
  M --> N["compose digest<br/>top N, seniority boost, themes, intro"]
  N --> O["Slack / Discord"]
  O --> P["status=delivered for accepted articles only"]
  K -. error .-> T["attempts+1; failed after 3"]
```

### Job lifecycle

```mermaid
sequenceDiagram
  participant UI as Web UI
  participant API as app
  participant DB as Postgres
  participant W as worker
  participant HC as Healthchecks.io
  UI->>API: POST /api/jobs/pipeline/run
  API->>DB: INSERT job_runs (status=queued)
  loop every 5 s
    W->>DB: claim oldest queued run (SKIP LOCKED)
    W->>DB: or start a scheduled run that is due
  end
  W->>DB: take advisory job lock
  W->>W: run stages, check stop flag between items
  W->>DB: UPDATE job_runs (succeeded/failed, stats, error)
  W->>HC: ping slug with exit status (scheduled runs)
  UI->>API: GET /api/runs (poll)
```

---

## 7. Recommended open-source technology stack

Each row answers: why it is needed, how it compares with today, what it costs, and whether it adds complexity.

| Need | Choice | Today | Resources | Complexity verdict |
|---|---|---|---|---|
| Database and vector search | PostgreSQL 17 + pgvector (`pgvector/pgvector:pg17` image) | Hosted Supabase Postgres + pgvector | About 60 to 120 MB RAM, a few hundred MB disk | Same engine and SQL as today, minus PostgREST, Auth and RLS. Any Postgres with pgvector works, including the existing Supabase database. |
| DB driver | psycopg 3 with `psycopg_pool` | supabase-py over HTTP, psycopg2 for migrations | Native, small | One driver instead of two; real transactions; no HTTP hop per query. |
| Job queue | Postgres table `job_runs` and article `status` column | Redis stream, consumer group, DLQ, retry keys | None extra | Removes a service. Transactions make "processed" and "saved" one step. |
| Scheduling | In-process loop using `croniter` in the worker | supercronic + static crontab | Negligible | Needed so schedules are editable in the UI. supercronic is kept out; cron syntax is unchanged. |
| LLM access | ~150 lines on `httpx` against the OpenAI-compatible `/chat/completions` API | LangChain, LangGraph, langchain-groq, langchain-openai, groq SDK | Removes roughly 60 MB of packages | NVIDIA, Groq, OpenAI, OpenRouter and local Ollama all speak this API. The graphs were linear, so plain functions are clearer. |
| Embeddings | sentence-transformers, all-mpnet-base-v2, CPU PyTorch | Same | About 450 MB RAM when loaded | Kept: existing embeddings stay valid and it runs offline. fastembed (ONNX) is a later option, see section 18. |
| Secret encryption | `cryptography` Fernet | pgcrypto in the database with the key sent over the wire | Small | Encryption happens in the app; the database never sees the key. |
| Web UI | Static HTML, CSS and vanilla JavaScript served by FastAPI | None | No build step, no Node | A settings console does not justify React or a bundler. |
| API | FastAPI + uvicorn | Same | Same | Kept. |
| CLI | Typer + Rich | Same | Same | Kept, without login. |
| Logging | loguru, text or JSON lines (`LOG_FORMAT=json`) | loguru text | Same | Kept, made configurable. |
| Retries | tenacity | Same | Same | Kept. |
| Export | `huggingface_hub` + `pyarrow` | + pandas | Removes pandas | Same parquet file and path in the dataset. |
| Monitoring | Healthchecks.io pings from the worker, `job_runs` history in the UI | cron wrapper script | None | Same check slugs, so existing checks keep working. |

Removed packages: supabase, upstash-redis, redis, langchain, langchain-core, langchain-groq, langchain-openai, langgraph, groq, keyring, pyjwt, pandas, psycopg2-binary.
Added packages: psycopg[binary,pool], croniter, cryptography, tzdata.

---

## 8. Database and configuration redesign

### Schema (Postgres schema `techpulse`)

```mermaid
erDiagram
  feeds ||--o{ articles : "feed_id"
  articles ||--o{ feedback : "article_id"
  feeds {
    bigint id PK
    text name
    text url UK
    bool is_active
    text etag
    text last_modified
    timestamptz last_fetched_at
    text last_status
    text last_error
    int consecutive_failures
  }
  articles {
    uuid id PK
    bigint feed_id FK
    text url
    text url_key UK
    text title
    text title_key
    text status "queued|ready|delivered|rejected|failed"
    text reject_reason
    int attempts
    real score
    real novelty_score
    real source_quality
    vector embedding "768"
    text summary
    text why_it_matters
    text_array topics
    timestamptz published_at
    timestamptz delivered_at
  }
  feedback {
    bigint id PK
    uuid article_id FK
    text signal
  }
  settings {
    text key PK "one row per group"
    jsonb value
  }
  job_runs {
    bigint id PK
    text job
    text trigger
    text status
    jsonb stats
    text error
  }
  llm_calls {
    bigint id PK
    text provider
    text model
    text purpose
    int prompt_tokens
    int completion_tokens
    int latency_ms
    bool ok
  }
```

Design notes:

- `articles` is both the queue and the archive. `url_key` (normalised URL) is unique, which makes de-duplication permanent for the retention window (P3). `title_key` catches syndicated copies.
- Rejected articles keep a row with `reject_reason`, score and text, which replaces the missing audit table (P2) and lets them be re-analysed after a threshold change.
- Source quality and interest centroids are computed from `articles` and `feedback` when a batch starts. There are no counters to drift (P5) and no separate feedback job.
- `article_events`, `telemetry`, `ai_inference_logs`, `data_compliance_metadata`, `bias_safety_reports`, `tenant_profiles`, `source_health` and `app_config` are not carried over. `job_runs` and `llm_calls` replace telemetry and inference logs with data the UI can show.
- Migrations are numbered SQL files recorded in `schema_migrations`, applied under an advisory lock by whichever process starts first. A failed migration stops startup (P12).

### Configuration tiers

```mermaid
flowchart LR
  ENV[".env (bootstrap only)<br/>DATABASE_URL, SECRET_KEY,<br/>ADMIN_PASSWORD, API_TOKEN"] --> APP
  DBS[("settings table<br/>everything else")] --> RES
  ENV2[".env legacy names<br/>GROQ_API_KEY, NVIDIA_*,<br/>API_BASE_URL, TOP_N_ARTICLES ..."] --> RES
  DEF["built-in defaults"] --> RES
  RES{"resolve each field:<br/>saved value, else env, else default"} --> APP["app + worker"]
```

- Only four values must live in the environment, because they are needed before the database can be read or they protect the database contents.
- Every other setting is declared once in code with its type, default, bounds, help text and secret flag. The API serves this schema, the UI renders forms from it, and the same code validates saves. The backend and UI cannot drift apart.
- Existing environment variables keep working as defaults, so the first start after the upgrade behaves like today. A value saved in the UI wins over the environment, and the UI shows where each value comes from.
- Secrets are stored encrypted, never returned by the API, and shown as "set, ends in ab12".
- Workers re-read settings at the start of every job and the scheduler re-reads schedules every loop, so changes apply without restarts.

---

## 9. Configuration UI specification

Single-page app at `/`, served by the `app` container. Same origin as the API, no CORS. Works without any CDN.

| Page | Purpose | Key interactions |
|---|---|---|
| Sign in | Admin password | Rate limited; session cookie (HttpOnly, SameSite=Strict, Secure behind HTTPS) |
| Dashboard | Health and activity at a glance | Component status (database, worker heartbeat, LLM, delivery channel), configuration problems, article counts by status, last and next run per job, recent failures, "Run now" buttons |
| Feeds | Manage sources | Add with live validation (fetch and parse before saving), bulk import, enable or disable, rename, delete, per-feed last fetch, error and stats |
| Interests | Topic filters | Tag editors for tracked, blocked and priority topics, with an explanation of how each is used |
| Articles | Review what the pipeline did | Filter by status and score, search titles, see rejection reasons, give feedback; "Ask" box for cited answers over saved articles |
| Runs | Job history | Status, trigger, duration, stats and error per run; auto-refresh while a run is active |
| Settings | Everything else, grouped | General, LLM primary, LLM fallback, Delivery, Pipeline tuning, Research, Schedule, Retention, Monitoring, Export. Each group: inline validation, Save, Reset field to default, "Test connection" where an integration exists |

Exposed settings and defaults:

| Group | Fields (default) |
|---|---|
| General | Display name (Tech Explorer), Public base URL for digest links (`API_BASE_URL`) |
| LLM primary | Enabled, Base URL (NVIDIA), API key, Summary / Research / Fast model |
| LLM fallback | Enabled, Base URL (Groq), API key, Summary / Research / Fast model |
| Delivery | Slack webhook, Discord webhook, Articles per digest (12) |
| Pipeline | Freshness window days (14), Items per feed (15), Batch size (50), Concurrency (3), Minimum content length (200), Delivery threshold (3.5), Breaking threshold (8.0), Near-duplicate similarity (0.92) |
| Research | Fact check (on), Web search (off), Tavily API key |
| Schedule | Time zone (UTC), cron and on/off for Collect (`0 */3 * * *`), Pipeline (`0 */6 * * *`), Export (`0 0 * * 0`), Purge (`0 1 * * 0`) |
| Retention | Keep articles for days (90) |
| Monitoring | Healthchecks ping key, Healthchecks URL |
| Export | Hugging Face token, Dataset repo id, Private (on) |
| Interests | Tracked, Blocked, Priority topics |

Not exposed, on purpose: scoring weights, cluster and similarity internals, HTTP timeouts, retry counts, embedding model name. Changing them needs code-level understanding and re-embedding.

Validation and feedback rules: numbers have bounds, URLs must be http(s), cron expressions are parsed, time zones must exist, lists are trimmed and de-duplicated. Errors come back per field and render next to the field. Every save and test shows a clear success or error message.

---

## 10. Security and reliability improvements

Security:

- Admin password compared in constant time; login attempts limited per client IP (Cloudflare `CF-Connecting-IP` aware).
- Session token signed with HMAC-SHA256, bound to a hash of the current password, so changing the password signs everyone out.
- State-changing API calls require JSON bodies and a same-origin `Origin` header, on top of SameSite=Strict cookies.
- Security headers: strict Content-Security-Policy (no inline script), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
- API docs disabled unless `DEBUG=true`.
- Secrets encrypted with Fernet using a key derived from `SECRET_KEY`; webhook URLs are never logged.
- Feedback links accept only the five known signals; redirect targets are limited to http(s) and non-internal hosts. Old links (with `user_id`) still verify.
- Database has no published port; the app port binds to 127.0.0.1 behind the tunnel.

Reliability:

- Fix P1: the research step returns and uses the LLM relevance score.
- Fix P4: a failed intro no longer blocks the digest.
- Article processing is idempotent per row; a crash leaves rows `queued` for the next run; three failed attempts mark a row `failed` with the error.
- One job at a time across worker and CLI, enforced by a Postgres advisory lock.
- On worker start, runs left `running` by a crash are marked `interrupted`.
- SIGTERM sets a stop flag that is checked between feeds and articles; compose gives 120 s.
- LLM calls retry transient errors with backoff, then fall back to the next provider; each call is recorded in `llm_calls`.
- Feed fetches use conditional requests and record consecutive failures per feed.
- Migrations fail loudly and block startup.
- Health: `/health` checks the database; the worker has its own heartbeat-based container health check; the dashboard shows the worker's last heartbeat.
- Backups: nightly `pg_dump` in custom format with rotation, plus a tested restore script.

---

## 11. Performance optimisation strategy

| Change | Effect |
|---|---|
| Direct SQL over a pooled connection instead of PostgREST HTTP calls and RPCs | Fewer round trips per article (about 12 HTTP calls become about 6 local queries) |
| Source quality and interest centroids computed once per batch | Removes per-article RPCs |
| Clustering removed (P6) | Two queries and one index fewer per article |
| Conditional GET with ETag and Last-Modified | Unchanged feeds cost a 304 and no parsing |
| Rejected articles keep their embedding | A syndicated copy of a rejected story is caught by the duplicate check, saving an LLM call |
| Redis, LangChain, LangGraph and pandas removed | Smaller image, faster start, less memory |
| Embedding model loaded lazily | The app process only loads it when "Ask" is used |
| HNSW index on article embeddings | Kept for duplicate and history lookups |

Not done, because a single user does not need it: horizontal scaling, external caches, read replicas, a message broker.

---

## 12. Detailed phased implementation plan

### Phase 1: Discovery and audit (done)

Read every module, schema, script, workflow and test. Ran the test suite (94 passing) and the linter (clean). Findings are sections 1 to 4.

### Phase 2: Architecture redesign (done in this document)

Target architecture, stack, schema and UI are sections 5 to 9.

### Phase 3: Backend hardening

1. New package `techpulse` with bootstrap config, logging and the connection pool.
2. Migration `001_initial.sql` and the migrations runner with an advisory lock.
3. Security helpers: encryption, signing, sessions.
4. Settings schema and store, including legacy environment defaults.
5. LLM client with retries, fallback and usage logging.
6. Embeddings module.
7. Feed fetching and the collect stage on the `articles` table.
8. Enrich stage: triage, embedding, duplicate check, novelty, quality, interest, heuristic gate, research with score, fact check, final gate (fixes P1 and P2).
9. Compose and deliver stages, ported with their tests (fixes P4, P16, P17).
10. Export and purge stages.
11. Job registry, advisory lock, run recording, worker loop with schedules, Healthchecks pings, graceful shutdown.
12. CLI on the new modules.
13. Legacy import command.

### Phase 4: Configuration UI

1. Auth: login, logout, session, API token, rate limit, security headers.
2. JSON API: status, settings (schema, save, test), feeds, interests, jobs and runs, articles, feedback, ask.
3. Public endpoints: health, click and feedback links, compatible with old links.
4. Static single-page UI for all pages in section 9.

### Phase 5: Integration and testing

1. Unit tests for pure logic (settings validation, scoring, feed parsing, delivery formatting, signing).
2. Integration tests against a real Postgres with pgvector (pipeline stages, job queue, API, legacy import).
3. Failure tests (LLM down, webhook rejected, feed errors, crash recovery).
4. Remove old packages, modules, scripts and dependencies.

### Phase 6: Deployment and documentation

1. Dockerfile without supercronic; compose with `db`, `app`, `worker`.
2. `deploy.sh` with secret bootstrapping, backup and restore scripts.
3. CI with a Postgres service for integration tests.
4. Rewrite README and docs: setup, configuration, operations, backup and restore, troubleshooting, upgrade from the Supabase version.

---

## 13. Task breakdown with priorities

P0 blocks everything after it. P1 is required for the release. P2 is valuable but can follow.

| ID | Task | Priority | Phase |
|---|---|---|---|
| T1 | Package skeleton, bootstrap config, logging, pool | P0 | 3 |
| T2 | Schema migration and runner | P0 | 3 |
| T3 | Security helpers | P0 | 3 |
| T4 | Settings schema, store, env defaults | P0 | 3 |
| T5 | LLM client | P0 | 3 |
| T6 | Embeddings | P0 | 3 |
| T7 | Collect stage | P0 | 3 |
| T8 | Enrich stage with research and scoring fix | P0 | 3 |
| T9 | Compose and deliver | P0 | 3 |
| T10 | Export and purge | P1 | 3 |
| T11 | Jobs, worker, scheduler, Healthchecks | P0 | 3 |
| T12 | CLI | P1 | 3 |
| T13 | Legacy import | P0 for the upgrade | 3 |
| T14 | Web auth and security headers | P0 | 4 |
| T15 | JSON API | P0 | 4 |
| T16 | Public link endpoints | P0 | 4 |
| T17 | UI | P0 | 4 |
| T18 | Integration test harness and tests | P0 | 5 |
| T19 | Remove obsolete code and dependencies | P1 | 5 |
| T20 | Docker, compose, deploy, backup, restore | P0 | 6 |
| T21 | CI | P1 | 6 |
| T22 | Documentation | P1 | 6 |

---

## 14. Dependencies between implementation tasks

```mermaid
flowchart LR
  T1 --> T2 --> T4
  T1 --> T3 --> T4
  T4 --> T5
  T4 --> T7
  T1 --> T6
  T5 --> T8
  T6 --> T8
  T7 --> T8
  T8 --> T9
  T5 --> T9
  T9 --> T11
  T10 --> T11
  T11 --> T12
  T2 --> T13
  T3 --> T13
  T3 --> T14
  T11 --> T15
  T14 --> T15
  T3 --> T16
  T15 --> T17
  T2 --> T18
  T15 --> T18
  T17 --> T19
  T18 --> T19
  T19 --> T20 --> T21
  T20 --> T22
```

---

## 15. Testing and validation strategy

| Layer | What | How |
|---|---|---|
| Unit | Settings validation and resolution, secret masking, signing and sessions, URL normalisation, scoring, theme grouping, Discord chunking and Slack truncation, LLM JSON cleaning, cron handling | pytest, no network, no database |
| Integration | Migrations on an empty database, collect into `articles`, enrich with stubbed LLM and embeddings, delivery marks only accepted rows, job queue claim and crash recovery, API auth and every route, legacy import from a simulated Supabase schema | pytest against a real Postgres with pgvector (`TEST_DATABASE_URL`); skipped when unset; a GitHub Actions service container in CI |
| Failure | LLM primary down then fallback, both down, webhook 400/404/429, feed timeout and 304, worker stop flag, interrupted runs | Mock transports for httpx; real database |
| Security | Unauthenticated access to every `/api` route, bad session, wrong password lockout, forged and legacy link tokens, internal redirect targets, secret values never in API responses | Integration tests |
| Static | Ruff | CI |
| Manual smoke | UI in a browser against a local stack | Checklist in `docs/operations.md` |

The integration suite is the main safety net: the old tests mocked Supabase call chains, which proved little about the queries.

---

## 16. Deployment strategy

- One image, three services: `db` (pgvector/pgvector:pg17, named volume, no ports), `app` (uvicorn on 127.0.0.1:8089), `worker` (`pulse worker`, heartbeat health check).
- `.env` holds `POSTGRES_PASSWORD`, `SECRET_KEY`, `ADMIN_PASSWORD`, optional `API_TOKEN`, plus any legacy variables that should act as defaults. `deploy.sh` creates `POSTGRES_PASSWORD` and `SECRET_KEY` if they are missing and never prints them.
- The first container to start applies migrations under an advisory lock.
- Upgrade from the Supabase version is automatic on the first deploy (see [operations](docs/operations.md#upgrading-from-techpulse-1x-supabase)):
  1. The owner adds `ADMIN_PASSWORD` to `.env`.
  2. `deploy.sh` copies the Supabase `DATABASE_URL` to `LEGACY_DATABASE_URL`, generates `POSTGRES_PASSWORD`, and keeps `ENCRYPTION_KEY` as the secret key (old links stay valid).
  3. Compose starts `db`, `app` and `worker`, and removes the old `scheduler`, `redis` and `api` containers as orphans.
  4. `deploy.sh` runs `pulse import-legacy --once`, which copies feeds, topics, webhooks, articles and feedback and records that it succeeded; later deploys skip it. A failure prints a warning and does not undo the deploy.
  5. The owner opens the UI and checks the dashboard. After a week of normal digests, the Supabase project can be paused.
- Rollback: the old image and Supabase are untouched, so checking out the previous commit and deploying restores the old system.
- Backups: `scripts/backup.sh` (pg_dump inside the `db` container, keeps the last 14) run from host cron; `scripts/restore.sh` restores a dump into a fresh database.

---

## 17. Acceptance criteria for every phase

| Phase | Criteria |
|---|---|
| 1 Discovery | Every module and data flow is described; tests and lint baseline recorded |
| 2 Redesign | Target architecture, stack, schema, UI and migration path documented with reasons |
| 3 Backend | All stages run against Postgres with no Supabase, Redis or LangChain imports; the LLM score reaches the final score; rejection reasons are stored; one job runs at a time; crash leaves no stuck state; integration tests pass |
| 4 UI | Every setting in section 9 can be viewed, validated, saved, reset and (where applicable) tested from the browser; secrets never leave the server in plain text; unauthenticated requests get 401; feeds and interests editable; runs visible and triggerable |
| 5 Testing | Unit and integration suites pass locally and in CI; failure scenarios covered; obsolete dependencies removed from `pyproject.toml` and `uv.lock` |
| 6 Deployment | `docker compose config` validates; deploy script bootstraps secrets and health-checks both processes; backup and restore scripts work; docs cover setup, configuration, upgrade, operations and troubleshooting |

---

## 18. Risks, trade-offs and mitigations

| Risk or trade-off | Mitigation |
|---|---|
| Self-hosting the database moves backups to the owner | Backup script verifies each dump with `pg_restore --list`; documented host cron line; restore script. The first production test restore exposed a missing pgvector extension; `restore.sh` now recreates it, and the fixed script was verified against a production dump. |
| Legacy import misses data | Import is idempotent and read-only on the source, prints counts per table, keeps article IDs; Supabase stays available until the owner pauses it |
| Using the real LLM score changes which articles pass the thresholds | Rejected rows keep their scores and reasons, and thresholds are editable in the UI, so tuning takes minutes |
| Removing PII scrubbing | It only ever touched public RSS text; owner secrets are now encrypted at rest |
| Removing event clustering | Its output was never read; the near-duplicate check still removes repeated coverage |
| Replacing LangChain with a small client | The OpenAI-compatible API is stable and shared by every configured provider; tests cover retries and fallback |
| Embedding model memory in two processes | The app loads the model only on the first "Ask"; fastembed (ONNX, about 100 MB) is a later option, at the cost of re-embedding the archive |
| A single admin password | Long random password, login rate limit, Cloudflare Access can be layered in front without code changes |
| In-process scheduler instead of supercronic | Same cron syntax; advisory lock prevents overlap; Healthchecks pings detect a dead worker |
| pgvector version differences between Supabase and the container | Only `vector`, `<=>`, `avg` and HNSW are used, all available since pgvector 0.5 |
