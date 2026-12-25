# Architecture

TechPulse 2 is a single-user application: one person, one server, one database. There are no accounts, tenants or roles. The security boundary is the single admin sign-in, plus signed digest links.

## Components

```mermaid
flowchart LR
    subgraph host["Docker Compose (one VM)"]
        app["app<br/>pulse serve<br/>FastAPI + static UI"]
        worker["worker<br/>pulse worker<br/>scheduler + job runner"]
        db[("db<br/>Postgres 17 + pgvector")]
        app --> db
        worker --> db
    end
    you(["You (browser)"]) -->|HTTPS via tunnel or proxy| app
    worker -->|RSS / Atom| feeds["Feeds"]
    worker -->|OpenAI-compatible API| llm["LLM providers<br/>primary + fallback"]
    worker -->|webhooks| chat["Slack / Discord"]
    chat -->|signed links| app
    worker -.->|optional| hc["Healthchecks.io"]
    worker -.->|optional| hf["Hugging Face dataset"]
```

| Component | Role | Code |
|---|---|---|
| `app` | Web UI, JSON API, digest link handling, `/health` | `src/techpulse/web/` |
| `worker` | Runs cron schedules and jobs queued from the UI; writes a heartbeat | `src/techpulse/jobs.py` |
| `db` | All state: settings, feeds, articles (also the work queue), feedback, job runs, AI call log | `migrations/` |
| CLI | `pulse` commands for operations and scripting | `src/techpulse/cli.py` |

Both containers run the same image. The worker is the only process that runs jobs, and a Postgres advisory lock guarantees that two jobs never run at once, even when one is started from the CLI.

## Pipeline

```mermaid
flowchart TD
    F[Feeds] --> C[collect]
    C -->|new URL and title| Q[(articles: queued)]
    C -->|blocked keyword| R[(rejected)]
    Q --> E[enrich]
    E -->|too short, blocked, duplicate, low heuristic score| R
    E -->|LLM summary + score >= threshold| RD[(ready)]
    E -->|error x3| FL[(failed)]
    RD --> D[deliver]
    D -->|accepted by a channel| DL[(delivered)]
    DL -->|Like / Dislike / Save| FB[(feedback)]
    FB -.->|source quality, interest centroids| E
```

**Collect** (`pipeline/collect.py`) fetches active feeds in parallel. It sends conditional requests (ETag and Last-Modified), waits at least 2 seconds between requests to the same host, and caps each feed at 10 MB. Entries older than the freshness window are skipped. An article is inserted only if its normalised URL is new and no article with the same normalised title arrived in the last 7 days. The title check is serialised with a transaction-level advisory lock, so parallel feeds cannot both insert the same story. Each feed records its last status and error, which the Feeds page shows.

**Enrich** (`pipeline/enrich.py`) takes a batch of queued articles and, for each:

1. Reads the article page when the feed text is shorter than the minimum, and scores the title alone if the page cannot be read. Rejects blocked keywords unless a tracked or priority topic also matches.
2. Embeds the article locally (all-mpnet-base-v2, 768 dimensions) and rejects it if it is at least `near_duplicate_threshold` similar to an earlier article.
3. Computes the heuristic score: novelty against recent articles, source quality from your feedback on that feed, topic match, priority topics, and similarity to the articles you liked minus those you disliked. A neutral 4.0 stands in for the LLM score. Articles that cannot reach the threshold even with a perfect LLM score are rejected here, which saves AI calls.
4. Asks the LLM for a summary, a "why it matters" line, a 0 to 10 relevance score and topics (`pipeline/research.py`). Related past articles, and optionally Tavily web results, are given as context. An optional second call checks the summary against the source text.
5. Computes the final score with the LLM score, and marks the article ready or rejected.

Every rejection stores its reason, scores and embedding, and keeps the article text, so a rejected article can be analysed again from the Articles page. An article that raises an error three times is marked failed.

**Deliver** (`pipeline/deliver.py`, `pipeline/compose.py`) selects the top articles, gives older ready articles a small boost so they are not starved, takes at most *Max articles per source* from any one feed, groups them into themed sections, and asks the LLM for a two-sentence introduction (the digest is sent without one if that call fails). It posts to Slack (Block Kit, up to 49 blocks) and Discord (split at 1900 characters). An article is marked delivered only if a channel accepted the message that contained it.

### Final score

```
score = 0.30 * llm_score            (0..10)
      + 0.20 * novelty      * 10    (0..1)
      + 0.15 * source_quality * 10  (0..1, (likes + 1) / (delivered + 2), floor 0.1)
      + 0.15 * topic_match  * 10    (0..1)
      + 0.05 * priority     * 10    (0 or 1)
      + 0.15 * interest     * 10    (0..1, from liked and disliked centroids)
```

The result is clamped to 0 to 10. Articles at or above the breaking threshold are prefixed with `BREAKING:`.

## Jobs and scheduling

```mermaid
sequenceDiagram
    participant UI as Browser
    participant App as app
    participant DB as Postgres
    participant W as worker
    UI->>App: POST /api/jobs/pipeline/run
    App->>DB: insert job_runs (queued), deduplicated
    App-->>UI: 202 {run_id}
    loop every few seconds
        W->>DB: claim queued run (SKIP LOCKED)
        W->>DB: cron due? create scheduled run
    end
    W->>DB: advisory job lock
    W->>W: run job (collect, enrich, deliver...)
    W->>DB: job_runs: succeeded / failed + stats
    W-->>W: ping Healthchecks (scheduled runs only)
    UI->>App: GET /api/runs (polls)
```

| Job | Does | Default schedule | Healthchecks slug |
|---|---|---|---|
| `pipeline` | collect, enrich, deliver; continues past a failed stage and reports all errors | `0 */6 * * *` | `techpulse-pipeline` |
| `collect` | fetch feeds | `0 */3 * * *` | `techpulse-collect` |
| `enrich` | analyse the queue | manual | |
| `deliver` | send a digest | manual | |
| `export` | upload analysed articles to a Hugging Face dataset as Parquet | `0 0 * * 0` | `techpulse-hf-export` |
| `purge` | delete data older than the retention period | `0 1 * * 0` | `techpulse-purge` |

Schedules are cron expressions in the configured time zone, and take effect without a restart. Runs missed while the worker was down are skipped, not replayed. On start, the worker marks runs left `running` by a crash as interrupted. On SIGTERM it stops taking work and lets the current stage finish (compose allows 120 seconds).

## Data model

All tables live in the `techpulse` schema (`migrations/001_initial.sql`).

```mermaid
erDiagram
    feeds ||--o{ articles : "feed_id"
    articles ||--o{ feedback : "article_id"
    settings { text key PK
               jsonb value }
    feeds { bigint id PK
            text url UK
            bool is_active
            text etag
            text last_status
            int consecutive_failures }
    articles { uuid id PK
               text url_key UK
               text title_key
               text status "queued|ready|delivered|rejected|failed"
               text reject_reason
               real score
               real llm_score
               vector embedding "768, HNSW cosine"
               text summary
               text[] topics }
    feedback { bigint id PK
               uuid article_id FK
               text signal }
    job_runs { bigint id PK
               text job
               text trigger "schedule|manual|cli"
               text status
               jsonb stats
               text error }
    llm_calls { bigint id PK
                text provider
                text model
                int latency_ms
                bool ok }
    runtime_state { text key PK
                    jsonb value }
```

The `articles` table is also the work queue: the status column replaces the Redis stream and dead-letter queue from version 1. Migrations are numbered SQL files applied in order under an advisory lock, and recorded in `techpulse.schema_migrations`. The app applies them on start, and a failed migration stops start-up.

## Security

| Concern | Control |
|---|---|
| UI and API access | One password (`ADMIN_PASSWORD`), compared in constant time; sign-in rate-limited to 10 attempts per 15 minutes per IP. Sessions are signed, HttpOnly, SameSite=Strict cookies (Secure over HTTPS) that last 7 days and become invalid when the password changes. Scripts use `Authorization: Bearer $API_TOKEN`. |
| CSRF | Cookie-authenticated writes must send JSON and come from the app's own Origin. |
| Browser | Strict CSP (`script-src 'self'`, no inline code), `X-Frame-Options: DENY`, `no-referrer`, `nosniff`; API responses are `no-store`. The UI builds the DOM with text nodes only. |
| Secrets at rest | API keys, tokens and webhook URLs saved in the UI are encrypted with Fernet (key derived from `SECRET_KEY`). The API never returns them, only whether a value is set and its last four characters. |
| Digest links | Click and feedback links carry an HMAC signature. Redirects go only to http(s) URLs that are not internal hosts. Links are rate-limited. Links from version 1 stay valid. |
| Network | Only `app` publishes a port, bound to 127.0.0.1. Postgres is reachable only on the compose network. Containers run as a non-root user. |
| Logs | Webhook URLs and keys are not logged; httpx request logging is turned down for this reason. |

## Design decisions

| Decision | Instead of | Why |
|---|---|---|
| One Postgres with pgvector | Supabase, plus Redis for the queue | One stateful service to run and back up. The queue volume (tens of articles per hour) does not need Redis. |
| Status column as the queue, `job_runs` for jobs | Redis streams with a DLQ | Every article's state and rejection reason can be queried, and nothing is lost when a worker restarts. |
| In-process scheduler (croniter) | supercronic with a crontab file | Schedules can be edited in the UI; runs show up in the same history as manual runs. |
| Small httpx LLM client | LangChain and LangGraph | Two calls per article do not need a framework. Retries, fallback and timeouts are explicit; any OpenAI-compatible provider works. |
| Settings in the database, validated by a schema | Environment variables and a per-tenant config table | Changes take effect without a redeploy; the UI form, the API and validation come from one declaration (`settings/schema.py`). |
| Vanilla JS UI, no build step | A SPA framework | A few forms and tables; no Node toolchain to maintain; works under a strict CSP. |
| Password sign-in | Supabase Auth, JWT and RLS | One user. Fewer moving parts, and no third-party identity service. |
